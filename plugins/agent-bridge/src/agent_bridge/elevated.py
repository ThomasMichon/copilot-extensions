"""Elevated sub-daemon launcher (Windows) for Capability 2.

The primary (non-elevated) agent-bridge cannot spawn an *elevated* Copilot
directly. Instead it launches a second agent-bridge instance -- the **elevated
sub-daemon** -- bound to a separate loopback port and running with a full admin
token, then relays elevated agents to it over ACP-over-WebSocket (see
``acp_connect.py`` and ``routes/acp_ws.py``). Because the whole sub-daemon is
elevated, any agent it spawns (e.g. an enlistment-based ``base_repo`` agent) runs
elevated -- no per-agent ``gsudo`` wrapping.

Isolation: the sub-daemon runs with ``AGENT_BRIDGE_CONFIG_DIR`` pointed at
``<primary config dir>/elevated`` so it has its own ``config.yaml`` (distinct
port + db), its own ``auth.yaml`` (token), and its own ``sessions.db``. Local
agents are still auto-discovered from the shared
``~/.agent-worktrees/projects.yaml``.

Elevation: a scheduled task with ``RunLevel=HIGHEST`` runs the daemon with the
admin token. Creating such a task requires elevation, so we register+run it via a
single ``Start-Process -Verb RunAs`` bootstrap (one UAC prompt). Subsequent
``schtasks /run`` calls within the session are prompt-free. This is the
Task-Scheduler mechanism chosen for the effort; the sub-daemon is session-scoped.

Security note (v1): the sub-daemon binds loopback only and is gated by its bearer
token, but that token lives in a user-readable file, so another process running
as the same user could in principle drive the elevated agent. Acceptable on a
single-user dev box; hardening (admin-only token / launch-nonce handshake) is
tracked separately.
"""

# This module intentionally shells out to Windows `schtasks`/`powershell` by name
# (S607) to manage a scheduled task (S603), and polls a fixed loopback HTTP health
# endpoint (S310). These are by-design and trusted here.
# ruff: noqa: S603, S607, S310

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from agent_procutil import no_window_kwargs
from typing import Any

import yaml
from zdd.routing import read_active_endpoint

from .acp_connect import ACP_CONNECT_TOKEN_ENV as ACP_CONNECT_TOKEN_ENV
from .config import config_dir, load_config
from .install_paths import elevated_task_name, install_dir

log = logging.getLogger("agent-bridge")

# Legacy fixed port for the elevated sub-daemon, kept ONLY as a
# backward-compatible discovery fallback (dotfiles #694). The sub-daemon now
# binds an OS-assigned ephemeral loopback port and advertises the actual port via
# its own routing table (``<primary>/elevated/active.json``); callers resolve it
# with ``discovered_port()``. This constant applies only when no routing table
# has been published yet (e.g. an older sub-daemon that still pinned 9281).
ELEVATED_PORT = 9281
TASK_NAME = elevated_task_name()
_SUBDIR = "elevated"

# The elevated sub-daemon self-terminates after this many seconds with no active
# sessions, so it does not linger once no host needs it. Because the scheduled
# task is persistent, the next request cold-starts it again headlessly (no UAC).
IDLE_SHUTDOWN_SECONDS = 600

# Per-probe /health timeout. A starting or loaded daemon can take more than a
# second to answer; a slow answer is still "alive" (see _health_state).
_HEALTH_TIMEOUT = 5.0
# Readiness polling backs off from 1s up to this delay.
_MAX_POLL_DELAY = 15.0
# Serializes the start-or-wait decision across threads in this process.
_START_LOCK = threading.Lock()


def elevated_dir() -> Path:
    """The sub-daemon's isolated config/state dir (``<primary>/elevated``)."""
    d = config_dir() / _SUBDIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def is_subdaemon() -> bool:
    """True only inside the bridge instance launched for elevated work."""
    return (
        config_dir().name.casefold() == _SUBDIR
        and is_process_elevated()
    )


def persisted_session_rows() -> list[dict[str, Any]]:
    """Read elevated sessions from disk without starting the sub-daemon.

    The primary daemon owns discovery even while the elevated daemon is
    idle-exited. Open its database read-only so listing cannot create, migrate,
    or otherwise mutate elevated state.
    """
    db_path = config_dir() / _SUBDIR / "sessions.db"
    if not db_path.is_file():
        return []

    try:
        conn = sqlite3.connect(
            f"{db_path.resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=0.25,
        )
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT sessions.*,
                       (SELECT COUNT(*) FROM turns
                        WHERE turns.session_id = sessions.id) AS turn_count
                FROM sessions
                ORDER BY updated_at DESC
                """
            ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        log.warning(
            "Failed to read persisted elevated sessions from %s",
            db_path,
            exc_info=True,
        )
        return []
    return [dict(row) for row in rows]


def _venv_python() -> str:
    """Path to the agent-bridge venv python that runs the daemon."""
    import sys

    # When running from the installed binstub venv, sys.executable is it.
    return sys.executable


def _seed_config(port: int) -> Path:
    """Write the sub-daemon's isolated config.yaml (own port + db; shared
    topologies so the same agents are discovered). Returns the elevated dir.

    The sub-daemon explicitly disables the credential relay
    (``enable_credential_relay=False``): the relay binds a fixed shared loopback
    port (9857) that the **primary** daemon already owns, so a second binder
    would collide and (via the relay's reclaim logic) evict the live primary --
    killing it. Local elevated agents reuse the primary daemon's relay on the
    same host, so the sub-daemon never needs its own.
    """
    ed = elevated_dir()
    primary = load_config()
    data = primary.model_dump(exclude_defaults=False)
    data["port"] = port
    data["bind"] = "127.0.0.1"
    data["db_path"] = str(ed / "sessions.db")
    data["enable_credential_relay"] = False
    if primary.consumer_telemetry_harnesses is not None:
        data["consumer_telemetry_harnesses"] = {}
    (ed / "config.yaml").write_text(
        yaml.dump(data, default_flow_style=False, sort_keys=False)
    )
    return ed


def _write_launcher(ed: Path, port: int) -> Path:
    """Write the task-action launcher.cmd that runs the elevated daemon.

    The daemon is started with ``--idle-shutdown`` so it exits once no host
    needs it; the persistent task lets the next request restart it headlessly.
    """
    py = _venv_python()
    log_path = ed / "elevated-daemon.log"
    launcher = ed / "launcher.cmd"
    launcher.write_text(
        "@echo off\r\n"
        f'set "AGENT_BRIDGE_INSTALL_DIR={install_dir()}"\r\n'
        f'set "AGENT_BRIDGE_CONFIG_DIR={ed}"\r\n'
        f'"{py}" -m agent_bridge start --port {port} --bind 127.0.0.1 '
        f'--idle-shutdown {IDLE_SHUTDOWN_SECONDS} '
        f'>> "{log_path}" 2>&1\r\n',
        encoding="ascii",
    )
    return launcher


def _write_bootstrap(ed: Path, launcher: Path, *, action: str) -> Path:
    """Write a privileged bootstrap .cmd (register the task, or end+delete it).

    Only the **first** registration is privileged: a ``/RL HIGHEST`` task is
    consented once via UAC here, after which ``schtasks /run`` / ``/end`` drive
    it with no further prompt (see ``_run_task`` / ``_end_task``).
    """
    if action == "start":
        # Route the task action through ``conhost.exe --headless`` so the
        # elevated daemon's launcher.cmd never surfaces a cmd console in the
        # interactive session. A bare ``.cmd`` task action (or -WindowStyle
        # Hidden) is ignored by the DefTerm handoff and flashes a window when the
        # /RL HIGHEST task fires; ``conhost --headless`` gives ``cmd /c`` its own
        # windowless console. Same idiom as the agent-dispatch/agent-bridge boot
        # tasks and the #872 at-logon launcher fix (#933).
        body = (
            "@echo off\r\n"
            f'schtasks /create /tn "{TASK_NAME}" '
            f'/tr "conhost.exe --headless cmd.exe /c \\"{launcher}\\"" '
            f"/sc ONCE /st 00:00 /RL HIGHEST /f\r\n"
            f'schtasks /run /tn "{TASK_NAME}"\r\n'
        )
        name = "bootstrap-start.cmd"
    else:
        body = (
            "@echo off\r\n"
            f'schtasks /end /tn "{TASK_NAME}" 2>nul\r\n'
            f'schtasks /delete /tn "{TASK_NAME}" /f 2>nul\r\n'
        )
        name = "bootstrap-stop.cmd"
    p = ed / name
    p.write_text(body, encoding="ascii")
    return p


def _task_registered() -> bool:
    """True if the persistent elevated scheduled task already exists."""
    try:
        out = subprocess.run(
            ["schtasks", "/query", "/tn", TASK_NAME],
            capture_output=True, text=True,
            **no_window_kwargs(),
        )
        return out.returncode == 0
    except OSError:
        return False


def _task_headless() -> bool:
    """True if the registered elevated task routes its action through ``conhost``.

    A task registered before the #933 headless fix runs ``launcher.cmd``
    directly, so when the interactive-session ``/RL HIGHEST`` task fires it
    flashes a ``cmd`` console window (a bare ``.cmd`` task action is not
    suppressed by the DefTerm handoff). Such a stale task is re-registered by
    ``ensure_running``. Detected via the task XML, which is locale-independent
    (unlike the ``/fo LIST`` "Task To Run" label).
    """
    try:
        out = subprocess.run(
            ["schtasks", "/query", "/tn", TASK_NAME, "/xml", "ONE"],
            capture_output=True, text=True,
            **no_window_kwargs(),
        )
        if out.returncode != 0:
            return False
        return "conhost" in (out.stdout or "").lower()
    except OSError:
        return False


def _run_task() -> int:
    """Start the registered task (elevated) without a UAC prompt.

    Running an already-consented ``/RL HIGHEST`` task needs no elevation, so
    this is headless. The task action re-reads ``launcher.cmd``, so config /
    flag changes written just before this call take effect.
    """
    out = subprocess.run(
        ["schtasks", "/run", "/tn", TASK_NAME], capture_output=True, text=True,
        **no_window_kwargs(),
    )
    if out.returncode != 0:
        log.warning(
            "schtasks /run failed: %s",
            (out.stderr or out.stdout or "").strip(),
        )
    return out.returncode


def _end_task() -> int:
    """Terminate the running task instance (elevated) without a UAC prompt."""
    out = subprocess.run(
        ["schtasks", "/end", "/tn", TASK_NAME], capture_output=True, text=True,
        **no_window_kwargs(),
    )
    return out.returncode


def _run_elevated(script: Path) -> int:
    """Run a .cmd elevated via a single UAC prompt; wait for completion."""
    ps = (
        f"$p = Start-Process -FilePath '{script}' -Verb RunAs -WindowStyle Hidden "
        f"-PassThru -Wait; exit $p.ExitCode"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
        capture_output=True,
        text=True,
        **no_window_kwargs(),
    )
    if proc.returncode != 0:
        log.warning(
            "elevated bootstrap exit=%s stderr=%s",
            proc.returncode, (proc.stderr or "").strip(),
        )
    return proc.returncode


def is_process_elevated() -> bool:
    """True if the current process holds an elevated (admin) token.

    Windows only; returns ``False`` on other platforms (and on any failure).
    This is the recursion guard for routing: the elevated sub-daemon runs
    elevated, so it spawns ``requires_admin`` agents locally instead of
    relaying back into itself (see ``relay_spawn_command``).
    """
    import sys

    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relay_applicable(requires_admin: bool) -> bool:
    """True if an elevated agent should be routed to the sub-daemon relay.

    Only on Windows, only for ``requires_admin`` agents, and only when *this*
    daemon is not already elevated (an elevated daemon spawns such agents
    locally -- relaying would recurse).
    """
    import sys

    if not requires_admin or sys.platform != "win32":
        return False
    return not is_process_elevated()


def relay_spawn_command(agent_name: str, *, port: int | None = None) -> list[str]:
    """Build the ``acp-connect`` relay command for an elevated agent.

    The primary (non-elevated) bridge spawns this as a ``type="command"``
    target; the relay shuttles stdio NDJSON to the elevated sub-daemon's
    ``WS /acp/<agent>`` endpoint, which drives the elevated copilot.
    Invoked via ``<python> -m agent_bridge`` (not the ``.cmd`` binstub) so
    forwarded arguments are not mangled by cmd.exe.

    The command carries no sub-daemon token: process listings expose every
    argument, so :func:`rekick_relay_command` supplies the token through the
    relay's environment at launch instead.
    """
    import sys

    if port is None:
        port = discovered_port()
    url = f"ws://127.0.0.1:{port}/acp/{agent_name}"
    return [sys.executable, "-m", "agent_bridge", "acp-connect", url, "--stdio"]


def relay_agent_from_command(spawn_command: list[str] | None) -> str | None:
    """Return the agent named by an elevated sub-daemon relay command."""
    if not spawn_command or "acp-connect" not in spawn_command:
        return None
    for arg in spawn_command:
        if isinstance(arg, str) and arg.startswith("ws://"):
            m = re.match(r"ws://127\.0\.0\.1:\d+/acp/(.+)$", arg)
            if m:
                return urllib.parse.unquote(m.group(1))
    return None


def relay_agent_for(spawn_command: list[str] | None) -> str | None:
    """If this process should drive an elevated relay, return its agent name.

    An elevated relay is ``... acp-connect ws://127.0.0.1:<port>/acp/<agent> ...``
    (see :func:`relay_spawn_command`), and only exists on the **non-elevated**
    primary (an elevated daemon spawns such agents locally). Used to re-kick +
    re-resolve the relay at (re)spawn time so a resume after the elevated
    sub-daemon idle-exited (600s) re-launches it and cold-resumes from disk,
    instead of 500ing on a dead port / stale token (dotfiles#1610). Returns None
    when this is not an elevated relay.
    """
    if is_process_elevated():
        return None
    return relay_agent_from_command(spawn_command)


def rekick_relay_command(agent: str, *, wait: float = 60.0) -> tuple[list[str], dict[str, str]]:
    """Re-kick the elevated sub-daemon (idempotent) and return a FRESH relay
    ``(command, env)`` for ``agent`` bound to its CURRENT port + token.

    The persisted relay command bakes in the port (and, for commands persisted
    before the token moved off the command line, a token), both of which go
    stale when the sub-daemon idle-exits and later rebinds an ephemeral port with
    a fresh token -- so a resume must rebuild, not replay. The token travels
    only in the returned environment. Raises ``RuntimeError`` (fail-soft,
    actionable) if the sub-daemon can't be started, which callers surface as a
    clean error rather than a raw connection 500 (dotfiles#1610).
    """
    token = ensure_running(wait=wait)
    return relay_spawn_command(agent), {ACP_CONNECT_TOKEN_ENV: token}


def discovered_port(fallback: int = ELEVATED_PORT) -> int:
    """Resolve the elevated sub-daemon's live loopback port (dotfiles #694).

    The sub-daemon binds an OS-assigned ephemeral port and advertises it via its
    own routing table at ``<primary>/elevated/active.json``. Returns the recorded
    active port, or the legacy fixed ``ELEVATED_PORT`` as a backward-compatible
    fallback when no table has been published yet. The listener is not verified
    here -- callers that need liveness use ``is_up``.
    """
    ep = read_active_endpoint(elevated_dir(), verify_listener=False)
    return ep.port if ep is not None else fallback


def _health_state(port: int | None = None, timeout: float = 1.0) -> str:
    """Probe ``/health``: ``"up"``, ``"busy"`` or ``"down"``.

    ``"busy"`` means something accepted the connection but did not answer
    healthy (slow, still starting, or dropped the connection). Only
    ``"down"`` (connection refused: nothing listening) is evidence that the
    daemon is gone.
    """
    if port is None:
        port = discovered_port()
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/health", timeout=timeout
        ) as resp:
            return "up" if resp.status == 200 else "busy"
    except urllib.error.HTTPError:
        return "busy"
    except urllib.error.URLError as exc:
        # Connect-phase failures arrive wrapped. Only a refused connection
        # proves nothing is listening; a timeout or reset means a listener.
        reason = exc.reason
        if isinstance(reason, ConnectionRefusedError):
            return "down"
        if isinstance(reason, (TimeoutError, socket.timeout, ConnectionError)):
            return "busy"
        return "down"
    except (TimeoutError, socket.timeout, ConnectionError, http.client.HTTPException):
        # Accepted, then timed out, reset or closed before a status line.
        return "busy"
    except OSError:
        return "down"


def is_up(port: int | None = None, timeout: float = 1.0) -> bool:
    """True if a bridge answers /health on the sub-daemon's loopback port.

    ``port`` defaults to the discovered (ephemeral) port; pass an explicit port
    to probe a specific one.
    """
    return _health_state(port, timeout) == "up"


# Startup tracking. On some machines the scheduled-task launch of the elevated
# daemon stalls for many minutes before Python runs, so a daemon that is not
# answering yet may simply still be starting. ``launch.json`` records when we
# last ran the task and the longest startup seen on this machine; the daemon
# publishing ``active.json`` marks the end of startup.
_LAUNCH_STAMP = "launch.json"
_STARTUP_GRACE_ENV = "AGENT_BRIDGE_ELEVATED_STARTUP_GRACE"
# Grace used before this machine has a measured startup. Chosen above the
# longest startup stall seen in the field (about 13 minutes); after the first
# measured startup the grace grows with what this machine actually needs.
_DEFAULT_STARTUP_GRACE_SECONDS = 900.0


def _read_launch_stamp() -> dict[str, Any]:
    try:
        data = json.loads((elevated_dir() / _LAUNCH_STAMP).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _published_at() -> float:
    """mtime of the sub-daemon's routing table (0 when never published)."""
    try:
        return (elevated_dir() / "active.json").stat().st_mtime
    except OSError:
        return 0.0


def _record_launch(now: float | None = None) -> None:
    """Stamp a task launch, keeping the longest startup measured so far."""
    now = time.time() if now is None else now
    prev = _read_launch_stamp()
    longest = float(prev.get("longest_startup_seconds") or 0.0)
    _write_launch_stamp({"launched_at": now, "longest_startup_seconds": longest})


def _dispatch_launch(launch: Any, what: str) -> None:
    """Stamp a launch, run it, and undo the stamp if it did not start.

    A stamp left by a failed dispatch would make the next caller wait out the
    whole startup grace for a daemon that was never started.
    """
    previous = _read_launch_stamp()
    _record_launch()
    try:
        rc = launch()
    except BaseException:
        _restore_launch_stamp(previous)
        raise
    if rc != 0:
        _restore_launch_stamp(previous)
        raise RuntimeError(f"Elevated sub-daemon launch failed: {what} exit {rc}")


def _restore_launch_stamp(previous: dict[str, Any]) -> None:
    if previous:
        _write_launch_stamp(previous)
        return
    try:
        (elevated_dir() / _LAUNCH_STAMP).unlink()
    except OSError:
        pass


def _write_launch_stamp(stamp: dict[str, Any]) -> None:
    try:
        (elevated_dir() / _LAUNCH_STAMP).write_text(json.dumps(stamp))
    except OSError:
        log.debug("Could not write elevated launch stamp", exc_info=True)


def _note_ready(now: float | None = None) -> None:
    """Record that the last launch is serving; measure its startup once.

    Measured from the first observed readiness, not from ``active.json``:
    normal shutdown rewrites that file, so its mtime tracks the daemon's
    whole lifetime rather than its startup.
    """
    stamp = _read_launch_stamp()
    launched = stamp.get("launched_at")
    if not isinstance(launched, (int, float)) or "ready_at" in stamp:
        return
    now = time.time() if now is None else now
    longest = float(stamp.get("longest_startup_seconds") or 0.0)
    stamp["ready_at"] = now
    stamp["longest_startup_seconds"] = max(longest, now - launched)
    _write_launch_stamp(stamp)


def _startup_grace(stamp: dict[str, Any]) -> float:
    """How long a launched-but-silent daemon is treated as still starting."""
    override = os.environ.get(_STARTUP_GRACE_ENV)
    if override:
        try:
            return max(0.0, float(override))
        except ValueError:
            log.warning("Ignoring invalid %s=%r", _STARTUP_GRACE_ENV, override)
    longest = float(stamp.get("longest_startup_seconds") or 0.0)
    return max(_DEFAULT_STARTUP_GRACE_SECONDS, 2.0 * longest)


def _task_state() -> tuple[str, float | None] | None:
    """Scheduled-task ``(state, last_run_epoch)`` or None if unknown.

    Uses the locale-independent ``ScheduledTask`` state enum rather than the
    translated ``schtasks /query`` status column.
    """
    ps = (
        f"$t = Get-ScheduledTask -TaskPath '\\' -TaskName '{TASK_NAME}' -ErrorAction Stop; "
        "$i = $t | Get-ScheduledTaskInfo; "
        "$r = if ($i.LastRunTime) { ([DateTimeOffset]$i.LastRunTime).ToUnixTimeSeconds() } else { '' }; "
        "\"$($t.State)|$r\""
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=60,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    state, _, last_run = (out.stdout or "").strip().partition("|")
    if out.returncode != 0 or not state:
        return None
    try:
        return state, float(last_run) if last_run else None
    except ValueError:
        return state, None


def _startup_in_progress(now: float | None = None) -> bool:
    """True while our last task launch may still be starting the daemon.

    Ending the task in this window kills a daemon that is merely slow to start
    and restarts the stall from zero, so callers must wait instead.
    """
    now = time.time() if now is None else now
    stamp = _read_launch_stamp()
    launched = stamp.get("launched_at")
    if not isinstance(launched, (int, float)):
        return False
    if "ready_at" in stamp or _published_at() >= launched:
        return False  # this launch got far enough to serve or publish
    if now - launched >= _startup_grace(stamp):
        return False
    task = _task_state()
    if task is None:
        return True
    state, last_run = task
    if state == "Running":
        return True
    # Not running: only proof the launch is gone once the task has actually
    # run since our stamp (LastRunTime has 1s resolution). Right after
    # `schtasks /run` the task may not have transitioned yet.
    return last_run is None or last_run < launched - 1


def read_token() -> str | None:
    """Read the sub-daemon's bearer token from its isolated auth.yaml."""
    auth = elevated_dir() / "auth.yaml"
    if not auth.exists():
        return None
    try:
        data = yaml.safe_load(auth.read_text()) or {}
        tok = data.get("token")
        return str(tok) if tok else None
    except Exception:
        return None


def _start_or_wait() -> Path:
    """Start the task unless a daemon is alive or still starting.

    Caller holds ``_START_LOCK``. Returns the elevated config dir.
    """
    # One probe: "up" or "busy" (alive, token may not be readable yet) both
    # mean never end it.
    state = _health_state(timeout=_HEALTH_TIMEOUT)

    ed = _seed_config(0)
    launcher = _write_launcher(ed, 0)

    if state != "down" or _startup_in_progress():
        # Something is listening but slow, or our last launch is still within
        # its startup window. Ending the task here would kill a live daemon
        # and restart a slow startup from zero (a restart cascade), so wait.
        log.info(
            "Elevated sub-daemon is %s; waiting instead of restarting it",
            "busy" if state != "down" else "still starting",
        )
    elif _task_registered() and _task_headless():
        # The task may be a zombie: schtasks reports the instance "Running"
        # while the daemon has actually idle-shut-down or died, leaving the
        # port dead. `schtasks /run` refuses to start a second instance, so
        # clear any stale instance first. `/end` terminates the task's whole
        # process tree so the restart can rebind the API port cleanly. (The
        # sub-daemon no longer hosts the credential relay, so there is no
        # orphaned 9857 relay child to reap -- see _seed_config.) A daemon
        # that answers at all, or is inside its startup grace, never gets here.
        _end_task()
        time.sleep(0.5)
        log.info(
            "Starting elevated sub-daemon headlessly via scheduled task "
            "(dynamic loopback port)",
        )
        _dispatch_launch(_run_task, "schtasks /run")
    else:
        # No task yet, OR a task registered before the #933 fix whose action runs
        # launcher.cmd directly and flashes a cmd console in the interactive
        # session. Either way (re)register through the elevated bootstrap:
        # `/create /f` force-overwrites a stale task with the conhost --headless
        # action. Overwriting a /RL HIGHEST task needs elevation, so a one-time
        # migration of an old task costs one UAC prompt (the same as the very
        # first registration); every subsequent start is headless.
        if _task_registered():
            # Clear any running stale instance before the force-overwrite.
            _end_task()
            time.sleep(0.5)
        bootstrap = _write_bootstrap(ed, launcher, action="start")
        log.info(
            "Registering elevated sub-daemon task (dynamic loopback port; "
            "expect one UAC prompt -- subsequent starts are headless)",
        )
        _dispatch_launch(lambda: _run_elevated(bootstrap), "elevated task registration")
    return ed


def ensure_running(*, wait: float = 60.0) -> str:
    """Ensure the elevated sub-daemon is up; return its bearer token.

    Idempotent and **headless after first use**: if already serving, returns the
    token. Otherwise it re-seeds config + launcher and starts the daemon. The
    very first start registers a persistent ``/RL HIGHEST`` scheduled task (one
    UAC prompt); every subsequent cold start runs that already-consented task
    via ``schtasks /run`` with **no** prompt.

    The sub-daemon binds an OS-assigned ephemeral loopback port (dotfiles #694,
    seeded via ``port 0``) and advertises it through ``<primary>/elevated/
    active.json``; callers resolve the live port with ``discovered_port()`` /
    ``is_up()``.
    """
    if is_up(timeout=_HEALTH_TIMEOUT):
        tok = read_token()
        if tok:
            _note_ready()
            return tok

    # Serialize the launch decision: two callers that both saw "down" must not
    # end each other's freshly started daemon. The second caller rechecks under
    # the lock and sees the first one's launch stamp. Readiness polling runs
    # outside the lock.
    with _START_LOCK:
        ed = _start_or_wait()

    deadline = time.time() + wait
    delay = 1.0
    while True:
        if is_up(timeout=_HEALTH_TIMEOUT):
            tok = read_token()
            if tok:
                _note_ready()
                log.info(
                    "Elevated sub-daemon ready on 127.0.0.1:%d", discovered_port(),
                )
                return tok
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, _MAX_POLL_DELAY)
    raise RuntimeError(
        f"Elevated sub-daemon did not become ready within {wait}s "
        f"(see {ed / 'elevated-daemon.log'})"
    )


def stop(*, deregister: bool = False) -> None:
    """Stop the elevated sub-daemon. Headless by default.

    Ends the running task instance via ``schtasks /end`` (no UAC) but **keeps**
    the persistent task registered so the next start stays headless. Pass
    ``deregister=True`` to also delete the task (one UAC) -- e.g. to fully
    uninstall or re-consent the elevation grant.
    """
    _end_task()
    if deregister:
        ed = elevated_dir()
        launcher = ed / "launcher.cmd"
        bootstrap = _write_bootstrap(ed, launcher, action="stop")
        _run_elevated(bootstrap)


def status() -> dict[str, Any]:
    """Return a small status dict for the sub-daemon."""
    port = discovered_port()
    up = is_up(port)
    info: dict[str, Any] = {"port": port, "up": up, "config_dir": str(elevated_dir())}
    try:
        out = subprocess.run(
            ["schtasks", "/query", "/tn", TASK_NAME, "/fo", "LIST"],
            capture_output=True, text=True,
            **no_window_kwargs(),
        )
        info["task_registered"] = out.returncode == 0
    except OSError:
        info["task_registered"] = False
    info["agents"] = _list_agents(port) if up else []
    return info


def _list_agents(port: int) -> list[str]:
    """List agent names the sub-daemon exposes (best-effort)."""
    tok = read_token()
    if not tok:
        return []
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/v1/agents",
        headers={"Authorization": f"Bearer {tok}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            data = json.loads(resp.read())
        agents = data.get("agents", data) if isinstance(data, dict) else data
        return [a.get("name", "?") for a in agents] if isinstance(agents, list) else []
    except Exception:
        return []
