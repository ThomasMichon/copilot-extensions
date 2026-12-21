"""Schedule independent app callbacks within one retained installation request."""

from __future__ import annotations

from collections.abc import Callable, Collection
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
import json
import subprocess
import sys
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .application_footprints import Application

_MAX_IN_FLIGHT = 4
_Callback = Callable[[], subprocess.CompletedProcess[str]]
# Activation-only ordering for apps whose startup queries a sibling's active
# selection when both are in the same batch, without turning the sibling into a
# hard install dependency for standalone single-app footprints.
_ACTIVATION_ORDER: dict[str, tuple[str, ...]] = {
    "agent-vault": ("agent-worktrees",),
}


def run_phase(
    applications: tuple[Application, ...], phase: str,
    prepare: Callable[[Application], _Callback],
    *,
    stream_output: bool = False,
    streamed_streams: Collection[str] = (),
) -> None:
    """Keep admission and reporting on the request thread; workers own finite children."""
    relayed_streams = set(streamed_streams) | ({"stdout", "stderr"} if stream_output else set())
    pending = {app.name: app for app in applications}
    present = set(pending)
    dependencies = {
        app.name: (
            tuple(dict.fromkeys((
                *app.dependencies,
                *(dep for dep in _ACTIVATION_ORDER.get(app.name, ()) if dep in present),
            )))
            if phase == "activate"
            else app.dependencies
        )
        for app in applications
    }
    running: dict[Future[subprocess.CompletedProcess[str]], Application] = {}
    outcomes: dict[str, str] = {}
    failures: dict[str, subprocess.CalledProcessError] = {}
    fatal: Exception | None = None
    gate = threading.Lock()
    stopped = threading.Event()

    def invoke(callback: _Callback) -> subprocess.CompletedProcess[str]:
        try:
            return callback()
        except subprocess.CalledProcessError:
            raise
        except BaseException:
            # Close admission before the executor exposes this future as finished.
            with gate:
                stopped.set()
            raise

    def report(app: Application, state: str, **details: object) -> None:
        outcomes[app.name] = state
        print(json.dumps({"application": app.name, "version": app.version, "phase": phase,
                          "outcome": state, **details}), flush=True)

    with ThreadPoolExecutor(max_workers=min(_MAX_IN_FLIGHT, len(applications)) or 1) as pool:
        while pending or running:
            for name, app in tuple(pending.items()):
                app_deps = dependencies[name]
                if fatal is not None or stopped.is_set():
                    report(app, "not-attempted", reason="request-interrupted")
                elif not all(dep in outcomes for dep in app_deps):
                    continue
                elif blocked := [dep for dep in app_deps if outcomes[dep] != "succeeded"]:
                    report(app, "blocked", dependencies=blocked)
                elif len(running) < _MAX_IN_FLIGHT:
                    try:
                        callback = prepare(app)
                        # Preparing the scoped child environment can outlast a peer.
                        with gate:
                            if stopped.is_set():
                                report(app, "not-attempted", reason="request-interrupted")
                            else:
                                if relayed_streams:
                                    print(
                                        json.dumps({
                                            "application": app.name,
                                            "version": app.version,
                                            "phase": phase,
                                            "outcome": "started",
                                        }),
                                        flush=True,
                                    )
                                running[pool.submit(invoke, callback)] = app
                    except Exception as error:
                        fatal = error
                        report(app, "unconfirmed", reason=type(error).__name__)
                else:
                    continue
                del pending[name]
            if not running:
                if pending:
                    raise ValueError("application dependency graph cannot make progress")
                break
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for job in done:
                app = running.pop(job)
                try:
                    result = job.result()
                except subprocess.CalledProcessError as error:
                    # The execution owner confirmed exit, not that startup had no effects.
                    failures[app.name] = error
                    report(app, "callback-failed", exit_code=error.returncode)
                    result = subprocess.CompletedProcess(error.cmd, error.returncode, error.stdout, error.stderr)
                except Exception as error:
                    # Unknown custody or deadline: admit no more callbacks, join admitted peers.
                    if fatal is None:
                        fatal = error
                    report(app, "unconfirmed", reason=type(error).__name__)
                    continue
                else:
                    report(app, "succeeded")
                if "stdout" not in relayed_streams and result.stdout:
                    print(result.stdout, end="" if result.stdout.endswith("\n") else "\n", flush=True)
                if "stderr" not in relayed_streams and result.stderr:
                    print(
                        result.stderr,
                        end="" if result.stderr.endswith("\n") else "\n",
                        file=sys.stderr,
                        flush=True,
                    )
    if fatal is not None:
        print(json.dumps({"state": "interrupted", "phase": phase, "applications": outcomes}), flush=True)
        raise fatal
    if failures:
        print(json.dumps({"state": "partial-failure", "phase": phase, "applications": outcomes}), flush=True)
        first = next(failures[app.name] for app in applications if app.name in failures)
        # Preserve the canonical settled-exit classification and original exit code.
        raise subprocess.CalledProcessError(first.returncode, first.cmd) from first
