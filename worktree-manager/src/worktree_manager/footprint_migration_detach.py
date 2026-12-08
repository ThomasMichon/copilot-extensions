"""The detached ``footprint migrate`` runner and its ``--status`` reader.

Quiesce and the drain end processes the invoking session depends on, and a
hosted session's own host holds migrated state, so ``--detach`` relaunches the
same migration as a durable detached process (``spawn_daemon``: the Windows WMI
durable launch, ``setsid`` on POSIX). The runner waits for its invoker to exit,
then runs the migration, appending progress lines and finally writing a receipt
that names what was stopped and started and how to roll back. Everything lives
in ``~/.copilot-extensions/footprint-migration/runner``; a previous run's files
move to ``runner/history/<stamp>`` when the next one starts.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import shutil
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from agent_procutil.daemon_instances import admit_daemon_instance

from . import footprint_migration_processes as processes
from . import footprint_migration_services as services
from . import footprint_migration_state as states
from .footprint_migration_copy import write_json_private
from .footprint_migration_sessions import HostedSession
from .mux_file_lock import _try_lock_file_once, _unlock_file

SCHEMA = "copilot-extensions.footprint-migration-runner"
RECEIPT_SCHEMA = "copilot-extensions.footprint-migration-runner-receipt"
RUNNER_SERVICE = "worktree-manager-footprint-migrate"
INVOKER_WAIT_S = 60.0
BIND_WAIT_S = 30.0
_TAIL = 20

Progress = Callable[[str], None]
# command, environment, working directory, log -> the runner's PID and its start
# ticks in the census's units (``None`` when unreadable)
Spawner = Callable[[list[str], dict[str, str], Path, Path], tuple[int, int | None]]


def runner_dir(home: Path) -> Path:
    return states.journal_root(home) / "runner"


def _read(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def read_state(home: Path) -> dict[str, Any] | None:
    state = _read(runner_dir(home) / "state.json")
    return state if state is not None and state.get("schema") == SCHEMA else None


def _update(home: Path, **changes: Any) -> dict[str, Any]:
    state = read_state(home) or {"schema": SCHEMA, "version": 1}
    state.update(changes)
    write_json_private(runner_dir(home) / "state.json", state)
    return state


def identity(pid: int, enumerator: processes.Enumerator) -> int | None:
    """The start ticks the census reports for ``pid`` (``-1`` when unknown)."""
    for process in enumerator():
        if process.pid == pid:
            return -1 if process.started is None else process.started
    return None


def alive(pid: int, started: int | None, enumerator: processes.Enumerator) -> bool | None:
    """Whether ``pid`` is still the process recorded; ``None`` when unknowable."""
    try:
        current = identity(pid, enumerator)
    except OSError:
        return None
    if current is None:
        return False
    return started is None or started == -1 or current == -1 or current == started


def active(home: Path, enumerator: processes.Enumerator) -> dict[str, Any] | None:
    """The recorded runner while it may still be running.

    An uncertain launch that never learned its runner's PID stays active until
    that runner binds its own identity or the launch is settled: the invoker's
    exit is no evidence the runner is gone.
    """
    state = read_state(home)
    if state is None or state.get("status") == "finished":
        return None
    if state.get("status") == "launch-uncertain" and not isinstance(state.get("pid"), int):
        return state
    pid = state.get("pid") or state.get("invokerPid")
    if not isinstance(pid, int):
        return None
    started = state.get("pidStarted") if state.get("pid") else state.get("invokerStarted")
    if alive(pid, started if isinstance(started, int) else None, enumerator) is False:
        return None
    return state


def progress_writer(home: Path) -> Progress:
    path = runner_dir(home) / "progress.log"

    def emit(message: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(f"{states.utc_now()} {message}\n")

    return emit


def runner_command(arguments: Sequence[str]) -> tuple[list[str], dict[str, str]]:
    """The interpreter command and scrubbed environment for a detached runner."""
    from .mux_daemon_process import direct_daemon_python, scrub_session_credentials
    from .runtime_identity import running_slot

    inherited = dict(os.environ)
    env = services.scrubbed_environment(scrub_session_credentials(inherited))
    python, extra = direct_daemon_python(sys.executable)
    command = [python]
    slot = running_slot()
    if slot is not None:
        bootstrap = slot / ".runtime-bootstrap" / "runtime_launcher.py"
        if not bootstrap.is_file() or not (slot / ".install-complete.json").is_file():
            raise RuntimeError("detach requires a constructed Manager runtime")
        command += ["-I", "-S", "-B", "-X", "utf8", str(bootstrap)]
        env["WORKTREE_MANAGER_ROOT"] = str(slot.parent.parent)
    else:
        command += ["-B", "-X", "utf8"]
        # A source run imports the Manager from its PYTHONPATH, anchored here
        # because the runner starts in its own directory (an empty entry is this one).
        if inherited.get("PYTHONPATH"):
            env["PYTHONPATH"] = os.pathsep.join(
                os.path.abspath(entry) for entry in inherited["PYTHONPATH"].split(os.pathsep)
            )
    command += ["-m", "worktree_manager", "footprint", "migrate", *arguments]
    env.update(extra)
    return command, env


def spawn_runner(
    command: list[str], env: dict[str, str], cwd: Path, log: Path,
) -> tuple[int, int | None]:
    """Launch the runner as a resident durable daemon that outlives its invoker.

    Its purpose is to keep running after the operator ends the invoking session,
    so it takes the durable launch (WMI on Windows, ``setsid`` on POSIX) rather
    than a finite worker that a caller's tree kill or outer Job would end. Its
    birth is read while the launch still holds the process, so a runner that
    dies starting never lends its PID to a later unrelated process.
    """
    from agent_procutil import spawn_daemon
    from agent_procutil.daemon_instances import DaemonInstanceSpec

    process = spawn_daemon(
        command, cwd=cwd, log_path=log, env=env, console_children=True,
        breakaway=True, contained_fallback=False, display="footprint migrate runner",
        instance=DaemonInstanceSpec(RUNNER_SERVICE, cwd, Path(__file__).resolve()),
    )
    pid = int(process.pid)
    return pid, processes.start_ticks(pid)


def _archive(home: Path) -> None:
    folder = runner_dir(home)
    files = [folder / name for name in ("state.json", "progress.log", "receipt.json", "runner.log")]
    present = [path for path in files if path.exists()]
    if not present:
        return
    stamp = states.utc_now().replace(":", "").replace("-", "")
    history = folder / "history" / stamp
    history.mkdir(parents=True, exist_ok=True)
    for path in present:
        shutil.move(str(path), str(history / path.name))


@contextlib.contextmanager
def _launch_lock(
    home: Path, *, wait: float = 0.0, sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> Iterator[bool]:
    """Hold ``runner/launch.lock``, trying for up to ``wait`` seconds; yields whether held."""
    folder = runner_dir(home)
    folder.mkdir(parents=True, exist_ok=True)
    deadline = monotonic() + wait
    with (folder / "launch.lock").open("a+b") as handle:
        while not _try_lock_file_once(handle):
            if monotonic() >= deadline:
                yield False
                return
            sleep(0.25)
        try:
            yield True
        finally:
            _unlock_file(handle)


def launch(
    home: Path, *, mode: str, arguments: Sequence[str], refusals: list[dict[str, Any]],
    report: dict[str, Any], spawner: Spawner = spawn_runner,
    enumerator: processes.Enumerator = processes.enumerate_processes,
) -> dict[str, Any]:
    """Start the detached runner once the invoker's assessment allows it.

    The launch lock spans the active-runner check through recording the spawned
    PID, so two concurrent launches can never both archive and start a runner.
    """
    base = {"action": "footprint-migrate", "mode": mode, "detach": True, **report}
    with _launch_lock(home) as held:
        if not held:
            return {**base, "outcome": "refused", "refusals": [
                *refusals, {"step": "detach", "reason": "runner-launching"},
            ]}
        return _launch_held(home, mode, arguments, refusals, base, spawner, enumerator)


def _launch_held(
    home: Path, mode: str, arguments: Sequence[str], refusals: list[dict[str, Any]],
    base: dict[str, Any], spawner: Spawner, enumerator: processes.Enumerator,
) -> dict[str, Any]:
    running = active(home, enumerator)
    if running is not None:
        unidentified = _unidentified(running)
        refusal: dict[str, Any] = {
            "step": "detach", "reason": "runner-active",
            "pid": None if unidentified else running.get("pid") or running.get("invokerPid"),
        }
        if unidentified:
            refusal["advice"] = _SETTLE_ADVICE
        refusals = [*refusals, refusal]
    if refusals:
        return {**base, "outcome": "refused", "refusals": refusals}
    folder = runner_dir(home)
    _archive(home)
    me = os.getpid()
    try:
        started = identity(me, enumerator)
    except OSError:
        started = None
    run_id = secrets.token_hex(8)
    _update(home, status="starting", runId=run_id, mode=mode, invokerPid=me,
            invokerStarted=started, argv=list(arguments), startedAt=states.utc_now())
    try:
        command, env = runner_command([*arguments, "--runner-of", str(me), "--run-id", run_id])
        pid, pid_started = spawner(command, env, folder, folder / "runner.log")
    except (OSError, RuntimeError, ValueError) as error:
        detail = f"{type(error).__name__}: {error}"
        survivor = _surviving_child(error, enumerator)
        if survivor is not None:
            return _launch_uncertain(home, base, run_id, detail, *survivor)
        _update(home, status="finished", outcome="refused", exitCode=2,
                finishedAt=states.utc_now(), error=detail)
        return {**base, "outcome": "refused", "refusals": [{
            "step": "detach", "reason": "detach-refused", "detail": detail,
        }]}
    if pid_started is None:
        try:
            pid_started = identity(pid, enumerator)
        except OSError:
            pid_started = None
    _update(home, pid=pid, pidStarted=pid_started)
    return {
        **base, "outcome": "detached", "pid": pid, "runId": run_id, "runnerDir": str(folder),
        "status": "worktree-manager footprint migrate --status",
    }


def _surviving_child(
    error: BaseException, enumerator: processes.Enumerator,
) -> tuple[int | None, int | None] | None:
    """The PID and start of a runner a failed launch may have left running.

    ``spawn_daemon`` can fail after creating the child without confirming its
    cleanup; that child may still migrate, so the launch is uncertain rather than
    refused. ``None`` when no child was created, its cleanup was confirmed, or it
    has already exited (it waits for this invoker before migrating anything).
    """
    if getattr(error, "process_created", False) is False:
        return None
    if getattr(error, "cleanup_confirmed", True) is True:
        return None
    created = getattr(error, "process_identity", None)
    pid = created[0] if isinstance(created, tuple) and created else (
        getattr(getattr(error, "process", None), "pid", None)
    )
    if not isinstance(pid, int) or isinstance(pid, bool):
        return None, None
    try:
        started = identity(pid, enumerator)
    except OSError:
        return pid, None
    return None if started is None else (pid, started)


def _launch_uncertain(
    home: Path, base: dict[str, Any], run_id: str, detail: str,
    pid: int | None, started: int | None,
) -> dict[str, Any]:
    """Keep the run reserved for a runner whose launch neither succeeded nor ended."""
    state = _update(home, status="launch-uncertain", pid=pid, pidStarted=started, error=detail)
    advice = [
        "the launch failed but its runner may still be running and may still "
        "migrate once this command exits: check "
        "'worktree-manager footprint migrate --status' before retrying",
    ]
    if _unidentified(state):
        advice.append(_SETTLE_ADVICE)
    return {
        **base, "outcome": "launch-uncertain", "pid": pid, "runId": run_id,
        "runnerDir": str(runner_dir(home)), "error": detail,
        "status": "worktree-manager footprint migrate --status", "advice": advice,
    }


_SETTLE_ADVICE = (
    "the runner's PID is unknown, so the launch stays reserved until it records itself; "
    "once no runner for it is running, clear it with "
    "'worktree-manager footprint migrate --settle-launch'"
)


def _unidentified(state: dict[str, Any]) -> bool:
    return state.get("status") == "launch-uncertain" and not isinstance(state.get("pid"), int)


def settle(
    home: Path, enumerator: processes.Enumerator | None = None,
) -> dict[str, Any]:
    """Release an uncertain launch's reservation once nothing shows its runner running.

    Refuses while the recorded PID is alive or any process carries the run's ID.
    The run ID is withdrawn under the launch lock, so a runner that starts later
    finds itself superseded when it binds and migrates nothing.
    """
    enumerate_now = enumerator or processes.enumerate_processes
    base = {"action": "footprint-migrate", "mode": "settle-launch", "runnerDir": str(runner_dir(home))}
    with _launch_lock(home) as held:
        if not held:
            return {**base, "outcome": "refused",
                    "refusals": [{"step": "detach", "reason": "runner-launching"}]}
        state = read_state(home) or {}
        if state.get("status") != "launch-uncertain":
            return {**base, "outcome": "refused", "refusals": [
                {"step": "detach", "reason": "nothing-to-settle", "status": state.get("status")},
            ]}
        run_id = state.get("runId")
        pid, started = state.get("pid"), state.get("pidStarted")
        try:
            listed = enumerate_now()
        except OSError as error:
            return {**base, "outcome": "refused", "refusals": [
                {"step": "detach", "reason": "census-unavailable", "detail": str(error)},
            ]}
        live = {
            process.pid for process in listed
            if isinstance(run_id, str) and run_id in (process.cmdline or "")
        }
        if isinstance(pid, int) and alive(
            pid, started if isinstance(started, int) else None, lambda: listed,
        ):
            live.add(pid)
        if live:
            return {**base, "outcome": "refused", "refusals": [
                {"step": "detach", "reason": "runner-may-be-running", "pids": sorted(live)},
            ]}
        settled_at = states.utc_now()
        _update(home, status="finished", outcome="launch-settled", runId=None,
                settledRunId=run_id, settledAt=settled_at, finishedAt=settled_at)
    return {**base, "outcome": "launch-settled", "runId": run_id}


def _wait_for(
    pid: int, started: int | None, enumerator: processes.Enumerator, timeout: float,
    sleep: Callable[[float], None], monotonic: Callable[[], float],
) -> bool:
    deadline = monotonic() + timeout
    while alive(pid, started, enumerator) is not False:
        if monotonic() >= deadline:
            return False
        sleep(0.5)
    return True


def _step_results(result: dict[str, Any], name: str) -> list[dict[str, Any]]:
    return [
        step["result"] for step in result.get("steps", ())
        if step.get("step") == name and isinstance(step.get("result"), dict)
    ]


def _step_error(result: dict[str, Any], name: str) -> str | None:
    for step in result.get("steps", ()):
        if step.get("step") == name and step.get("error"):
            return str(step["error"])
    return None


_ROLLBACK = "worktree-manager footprint migrate --rollback --detach"
_APPLY = "worktree-manager footprint migrate --apply --detach"


def _failed_advice(result: dict[str, Any], selector: str | None) -> str:
    """Advice for a failed run, from what the result and the selector actually show."""
    named = "the selector could not be read" if selector is None else (
        f"the '{selector}' footprint is selected"
    )
    if "receipt" in result:
        # The migration finished; only something after it, such as the release, failed.
        back = _ROLLBACK if result.get("mode") == "apply" else _APPLY
        return f"the migration completed; {named}: to go back, run '{back}'"
    if result.get("resumeSkipped") or _step_results(result, "keep"):
        kept = _step_error(result, "keep")
        failure = f"; starting its services failed: {kept}" if kept else ""
        # The kept footprint is the incoming one, so only the opposite migration returns.
        back = _APPLY if result.get("mode") == "rollback" else _ROLLBACK
        return (
            f"the incoming footprint stays selected{failure}: inspect the journal, then, "
            f"to return to the outgoing footprint, run '{back}'"
        )
    mode = result.get("mode")
    if mode not in ("apply", "rollback"):
        return f"the migration failed; {named}: inspect the progress log and journal"
    outgoing = "legacy" if mode == "apply" else "new"
    if selector != outgoing:
        return f"the migration failed and {named}, not the outgoing one: inspect the journal"
    handoff = _step_error(result, "handoff")
    manager = (
        f"; handing its Manager daemon back failed ({handoff}): run "
        "'worktree-manager mux-daemon ensure'" if handoff else ""
    )
    if result.get("resumeError"):
        return (
            "the outgoing footprint stays selected but restarting its services failed: "
            f"{result['resumeError']}{manager}"
        )
    resumed = any(
        step.get("step") == "resume" and "error" not in step for step in result.get("steps", ())
    )
    if resumed:
        return f"the outgoing footprint stays selected and its services were restarted{manager}"
    return f"the outgoing footprint stays selected; no services were stopped{manager}"


def summarize(result: dict[str, Any], selector: str | None = None) -> dict[str, Any]:
    """What was stopped and started, the operator steps left, and how to go back.

    ``selector`` is the install-footprint selector read after the migration; the
    advice for a failed run follows it and the recorded steps, never an assumption.
    """
    stopped = [app for entry in _step_results(result, "quiesce") for app in entry.get("stopped", ())]
    started = [
        app for name in ("switch", "keep", "resume") for entry in _step_results(result, name)
        for app in entry.get("started", ())
    ]
    notes = sorted({
        note for name in ("quiesce", "switch") for entry in _step_results(result, name)
        for note in entry.get("notes", ())
    })
    waiting = [
        holder for entry in _step_results(result, "quiesce")
        for holder in entry.get("waitingFor", ())
    ]
    stopped_sessions = [
        str(worktree) for entry in _step_results(result, "quiesce")
        if isinstance(hosted := entry.get("sessions"), dict)
        for worktree in hosted.get("stopped", ())
    ]
    relaunched = [
        session for entry in _step_results(result, "relaunch")
        for session in entry.get("relaunched", ())
    ]
    relaunch_failed = [
        session for entry in _step_results(result, "relaunch")
        for session in entry.get("failed", ())
    ]
    outcome = result.get("outcome")
    advice: list[str] = []
    maintenance = result.get("maintenance")
    if result.get("uncertain"):
        # Nothing was restarted and maintenance is held on purpose: only the recorded
        # recovery is safe, whatever the selector reads now.
        advice.append(str(result.get("recovery") or "inspect the journal"))
    elif isinstance(maintenance, dict) and maintenance.get("released") is False:
        advice.append(
            f"maintenance was not released ({maintenance.get('error')}); "
            "~/.copilot-extensions/maintenance.json still holds agent work"
        )
    if result.get("selectionMarkerError"):
        advice.append(
            "the selection marker ~/.copilot-extensions/footprint-migration/selected.json "
            f"could not be written ({result['selectionMarkerError']}): writers still running "
            "the other footprint are not refused; restart every session or process started "
            "before the migration"
        )
    advice += _relaunch_advice(result, relaunch_failed)
    if outcome == "applied":
        advice.append(f"to return to the legacy footprint: {_ROLLBACK}")
    elif outcome == "rolled-back":
        advice.append(f"to migrate again: {_APPLY}")
    elif outcome == "stopped-before-copy":
        if result.get("resumeError"):
            advice.append(
                "nothing was copied or switched, but restarting the stopped services "
                f"failed ({result['resumeError']}): they stay down until started with "
                "their own commands; end the listed holders, then retry"
            )
        else:
            advice.append("nothing was copied or switched: end the listed holders, then retry")
    elif outcome == "refused":
        advice.append("nothing changed: resolve the refusals, then retry")
    elif not result.get("uncertain"):
        advice.append(_failed_advice(result, selector))
    return {
        "stopped": stopped, "started": started, "operatorSteps": waiting,
        "notes": notes, "sessionsStopped": stopped_sessions, "relaunched": relaunched,
        "relaunchFailed": relaunch_failed, "advice": advice,
    }


def _manual_resumes(result: dict[str, Any]) -> list[str]:
    """The resume command for every session quiesce recorded."""
    commands: list[str] = []
    for entry in _step_results(result, "quiesce"):
        hosted = entry.get("sessions")
        if not isinstance(hosted, dict):
            continue
        confirmed = {str(worktree) for worktree in hosted.get("stopped", ())}
        for record in hosted.get("found", ()):
            if not isinstance(record, dict):
                continue
            session = HostedSession.from_record(record)
            if session.worktree_id not in confirmed:
                # Its stop was not confirmed: resume the head, which embody refuses while live.
                session = HostedSession.from_record({**record, "sessionId": None})
            commands.append(session.manual())
    return commands


def _relaunch_advice(result: dict[str, Any], failed: list[dict[str, Any]]) -> list[str]:
    """How to resume the hosted sessions the migration stopped and did not relaunch."""
    skipped = result.get("relaunchSkipped")
    if skipped:
        commands = _manual_resumes(result)
        if not commands:
            return []
        why = {
            "maintenance-not-released": "while maintenance is held",
            "handoff-failed": "since handing the Manager daemon back failed; run "
                              "'worktree-manager mux-daemon ensure' first",
        }.get(str(skipped), "since the incoming footprint's services did not start")
        return [f"stopped sessions were not relaunched {why}; once resolved, resume each: "
                + "; ".join(commands)]
    if failed:
        lines = ["resume each session that did not relaunch: "
                 + "; ".join(str(entry.get("manual")) for entry in failed)]
        uncertain = sorted({str(entry.get("project")) for entry in failed if entry.get("uncertain")})
        if uncertain:
            # A timed-out embody may still bring its session up; a second launch would race it.
            lines.append("some relaunches timed out and may still complete: first check "
                         + "; ".join(f"agent-worktrees --project {project} list"
                                     for project in uncertain))
        return lines
    if result.get("relaunchError"):
        commands = _manual_resumes(result)
        if commands:
            return [f"relaunching sessions failed ({result['relaunchError']}); resume each: "
                    + "; ".join(commands)]
    return []


def _selector(home: Path) -> str | None:
    from .application_footprints import install_footprint

    try:
        return install_footprint(home)
    except (OSError, ValueError):
        return None


def _owns(home: Path, run_id: str | None) -> bool:
    """Whether the recorded run is still ``run_id``'s (always, for an unbound run)."""
    return run_id is None or (read_state(home) or {}).get("runId") == run_id


def _bind(
    home: Path, run_id: str | None, enumerator: processes.Enumerator, wait: float,
    sleep: Callable[[float], None], monotonic: Callable[[], float],
) -> str | None:
    """Record this runner's identity while its run is still the recorded one.

    Serialized with launches and ``settle`` by the launch lock, so a run settled or
    superseded before this point never starts migrating. ``None`` once bound, else
    the refusal reason.
    """
    with _launch_lock(home, wait=wait, sleep=sleep, monotonic=monotonic) as held:
        if not held:
            return "runner-unbound"
        if not _owns(home, run_id):
            return "runner-superseded"
        me = os.getpid()
        try:
            mine = identity(me, enumerator)
        except OSError:
            mine = None
        _update(home, status="running", pid=me, pidStarted=mine, runningAt=states.utc_now())
    return None


def run(
    home: Path, invoker: int, migrate: Callable[[Progress], dict[str, Any]], *,
    run_id: str | None = None,
    enumerator: processes.Enumerator = processes.enumerate_processes,
    wait: float = INVOKER_WAIT_S, sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic, bind_wait: float = BIND_WAIT_S,
) -> dict[str, Any]:
    """The runner: wait for the invoker, migrate, then write the receipt.

    A runner bound to ``run_id`` writes the state and receipt only while that run
    is still the recorded one; a superseded runner migrates nothing and writes nothing.
    """
    if not _owns(home, run_id):
        return {"action": "footprint-migrate", "outcome": "refused", "refusals": [
            {"step": "detach", "reason": "runner-superseded", "runId": run_id},
        ]}
    progress = progress_writer(home)
    state = read_state(home) or {}
    started = state.get("invokerStarted") if state.get("invokerPid") == invoker else None
    if not _wait_for(invoker, started if isinstance(started, int) else None, enumerator, wait,
                     sleep, monotonic):
        progress(f"invoker {invoker} still running after {wait:.0f}s; the drain waits for it")
    refused = _bind(home, run_id, enumerator, bind_wait, sleep, monotonic)
    if refused is not None:
        return {"action": "footprint-migrate", "outcome": "refused", "refusals": [
            {"step": "detach", "reason": refused, "runId": run_id},
        ]}
    me = os.getpid()
    progress(f"runner {me} started")
    try:
        result = migrate(progress)
    except Exception as error:  # noqa: BLE001 - the receipt must still be written
        result = {"action": "footprint-migrate", "outcome": "failed",
                  "error": f"{type(error).__name__}: {error}"}
    if not _owns(home, run_id):
        return result
    selector = _selector(home)
    receipt = {
        "schema": RECEIPT_SCHEMA, "version": 1, "finishedAt": states.utc_now(),
        "selector": selector, "summary": summarize(result, selector), "result": result,
    }
    write_json_private(runner_dir(home) / "receipt.json", receipt)
    _update(home, status="finished", outcome=result.get("outcome"), finishedAt=receipt["finishedAt"])
    progress(f"finished: {result.get('outcome')}")
    return result


def runner_entry(
    home: Path, invoker: int, migrate: Callable[[Progress], dict[str, Any]], *,
    run_id: str | None = None,
) -> dict[str, Any]:
    """The detached runner process: admit its daemon instance, then run."""
    with admit_daemon_instance(
        "worktree-manager-footprint-migrate", source=Path(__file__).resolve(),
        runtime_root=runner_dir(home), purpose="production",
    ):
        return run(home, invoker, migrate, run_id=run_id)


def status(
    home: Path, enumerator: processes.Enumerator = processes.enumerate_processes,
) -> dict[str, Any]:
    """The runner's state, receipt summary and the last progress lines."""
    folder = runner_dir(home)
    state = read_state(home)
    report: dict[str, Any] = {"action": "footprint-migrate", "mode": "status",
                              "runnerDir": str(folder), "state": state}
    if state is None:
        report["outcome"] = "no-runner"
        return report
    if state.get("status") != "finished":
        report["running"] = active(home, enumerator) is not None
        if _unidentified(state):
            report["settle"] = _SETTLE_ADVICE
    receipt = _read(folder / "receipt.json")
    if receipt is not None:
        recorded = receipt.get("result")
        result: dict[str, Any] = recorded if isinstance(recorded, dict) else {}
        report["receipt"] = {
            "path": str(folder / "receipt.json"), "summary": receipt.get("summary"),
            "outcome": result.get("outcome"), "migrationId": result.get("migrationId"),
            "journal": result.get("journal"),
        }
    try:
        lines = (folder / "progress.log").read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    report["progress"] = lines[-_TAIL:]
    report["outcome"] = state.get("outcome") or state.get("status")
    return report
