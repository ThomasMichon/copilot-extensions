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

import json
import os
import shutil
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from . import footprint_migration_processes as processes
from . import footprint_migration_services as services
from . import footprint_migration_state as states
from .footprint_migration_copy import write_json_private

SCHEMA = "copilot-extensions.footprint-migration-runner"
RECEIPT_SCHEMA = "copilot-extensions.footprint-migration-runner-receipt"
INVOKER_WAIT_S = 60.0
_TAIL = 20

Progress = Callable[[str], None]
# command, environment, working directory, log -> the runner's PID
Spawner = Callable[[list[str], dict[str, str], Path, Path], int]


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
    """The recorded runner while it may still be running."""
    state = read_state(home)
    if state is None or state.get("status") == "finished":
        return None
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
        # A source run imports the Manager from its PYTHONPATH.
        if inherited.get("PYTHONPATH"):
            env["PYTHONPATH"] = inherited["PYTHONPATH"]
    command += ["-m", "worktree_manager", "footprint", "migrate", *arguments]
    env.update(extra)
    return command, env


def spawn_runner(command: list[str], env: dict[str, str], cwd: Path, log: Path) -> int:
    from agent_procutil.daemon_instances import DaemonInstanceSpec, spawn_finite_worker

    process = spawn_finite_worker(
        command, cwd=cwd, log_path=log, env=env, console_children=True,
        instance=DaemonInstanceSpec(
            "worktree-manager-footprint-migrate", cwd, Path(__file__).resolve(),
            lifecycle="finite-worker",
        ),
    )
    return int(process.pid)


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


def launch(
    home: Path, *, mode: str, arguments: Sequence[str], refusals: list[dict[str, Any]],
    report: dict[str, Any], spawner: Spawner = spawn_runner,
    enumerator: processes.Enumerator = processes.enumerate_processes,
) -> dict[str, Any]:
    """Start the detached runner once the invoker's assessment allows it."""
    base = {"action": "footprint-migrate", "mode": mode, "detach": True, **report}
    running = active(home, enumerator)
    if running is not None:
        refusals = [*refusals, {"step": "detach", "reason": "runner-active",
                                "pid": running.get("pid") or running.get("invokerPid")}]
    if refusals:
        return {**base, "outcome": "refused", "refusals": refusals}
    folder = runner_dir(home)
    _archive(home)
    me = os.getpid()
    try:
        started = identity(me, enumerator)
    except OSError:
        started = None
    _update(home, status="starting", mode=mode, invokerPid=me, invokerStarted=started,
            argv=list(arguments), startedAt=states.utc_now())
    try:
        command, env = runner_command([*arguments, "--runner-of", str(me)])
        pid = spawner(command, env, folder, folder / "runner.log")
    except (OSError, RuntimeError, ValueError) as error:
        _update(home, status="finished", outcome="refused", exitCode=2,
                finishedAt=states.utc_now(), error=f"{type(error).__name__}: {error}")
        return {**base, "outcome": "refused", "refusals": [{
            "step": "detach", "reason": "detach-refused",
            "detail": f"{type(error).__name__}: {error}",
        }]}
    _update(home, pid=pid)
    return {
        **base, "outcome": "detached", "pid": pid, "runnerDir": str(folder),
        "status": "worktree-manager footprint migrate --status",
    }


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


def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """What was stopped and started, the operator steps left, and how to go back."""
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
    outcome = result.get("outcome")
    rollback = "worktree-manager footprint migrate --rollback --detach"
    if outcome == "applied":
        advice = [f"to return to the legacy footprint: {rollback}"]
    elif outcome == "rolled-back":
        advice = ["to migrate again: worktree-manager footprint migrate --apply --detach"]
    elif outcome == "stopped-before-copy":
        advice = ["nothing was copied or switched: end the listed holders, then retry"]
    elif outcome == "refused":
        advice = ["nothing changed: resolve the refusals, then retry"]
    elif result.get("resumeSkipped") or _step_results(result, "keep"):
        advice = [
            "the incoming footprint stays selected: inspect the journal, then run "
            f"'{rollback}' or the apply again"
        ]
    else:
        advice = ["the outgoing footprint stays selected and its services were restarted"]
    return {
        "stopped": stopped, "started": started, "operatorSteps": waiting,
        "notes": notes, "advice": advice,
    }


def run(
    home: Path, invoker: int, migrate: Callable[[Progress], dict[str, Any]], *,
    enumerator: processes.Enumerator = processes.enumerate_processes,
    wait: float = INVOKER_WAIT_S, sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """The runner: wait for the invoker, migrate, then write the receipt."""
    progress = progress_writer(home)
    state = read_state(home) or {}
    started = state.get("invokerStarted") if state.get("invokerPid") == invoker else None
    if not _wait_for(invoker, started if isinstance(started, int) else None, enumerator, wait,
                     sleep, monotonic):
        progress(f"invoker {invoker} still running after {wait:.0f}s; the drain waits for it")
    me = os.getpid()
    try:
        mine = identity(me, enumerator)
    except OSError:
        mine = None
    _update(home, status="running", pid=me, pidStarted=mine, runningAt=states.utc_now())
    progress(f"runner {me} started")
    try:
        result = migrate(progress)
    except Exception as error:  # noqa: BLE001 - the receipt must still be written
        result = {"action": "footprint-migrate", "outcome": "failed",
                  "error": f"{type(error).__name__}: {error}"}
    receipt = {
        "schema": RECEIPT_SCHEMA, "version": 1, "finishedAt": states.utc_now(),
        "summary": summarize(result), "result": result,
    }
    write_json_private(runner_dir(home) / "receipt.json", receipt)
    _update(home, status="finished", outcome=result.get("outcome"), finishedAt=receipt["finishedAt"])
    progress(f"finished: {result.get('outcome')}")
    return result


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
