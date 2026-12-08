"""The real step receivers ``footprint migrate`` drives.

Stage prepares the app footprint, either from an explicit prepared footprint or
by acquiring a source and preparing it, and stages every installed application
into ``apps/``. Quiesce stops each running service through its global
launcher's declared stop verb; other holders are named operator steps that the
drain waits for. Switch snapshots the launchers, activates the staged
applications (setup rewrites the launchers, and Manager activation retires the
outgoing Manager daemon) and starts the stopped services through the incoming
launchers. A rollback restores the launchers the applied migration recorded,
ensures the legacy Manager daemon, retires the app-footprint one and starts the
services, plus any a kept failure of that migration left stopped. Undo after a
failed switch stops what the switch started and puts the outgoing launchers back
while the incoming side is still selected, so a failure there keeps the incoming
footprint whole; once the selector is back, the Manager daemon is handed back
under that selection and resume restarts services. A failed stop reports the
stops it confirmed. Starting services always tries every one and reports every
failure together, so one failing service never leaves the others stopped.

Quiesce first stops the hosted Copilot sessions of every migrated project
(``footprint_migration_sessions``) and records them in the migration folder;
once maintenance is released, relaunch resumes each through the selected
footprint, so no session keeps the outgoing footprint's environment.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from . import footprint_migration_processes as processes
from . import footprint_migration_services as services
from . import footprint_migration_sessions as sessions
from . import footprint_migration_state as states

if TYPE_CHECKING:
    from .footprint_migration import Context

FORWARD = "legacy-to-new"
# Preparation accepts at most two hours; activation and setup share the rest.
STAGE_DEADLINE_S = 7000.0
SERVICE_TIMEOUT_S = 300.0
_NOT_RUNNING = {"agent-vault": 1}
_TIMED_OUT, _UNLAUNCHABLE = 124, 127

Runner = Callable[[Sequence[str], Mapping[str, str], float, Path], int]
Retire = Callable[[Path], dict[str, Any]]


class StepFailed(RuntimeError):
    """A step that kept going past failures: every failure, and what it did do."""

    def __init__(self, failures: list[str], partial: dict[str, Any]) -> None:
        super().__init__("; ".join(failures))
        self.failures = failures
        self.partial = partial


def _failure(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


@dataclass(frozen=True)
class AppPlan:
    """One application a footprint stages, with the global commands it publishes."""

    name: str
    version: str
    commands: tuple[str, ...]


class Footprints(Protocol):
    """Footprint production and application setup."""

    def preflight(self, home: Path, prepared: bool) -> list[dict[str, Any]]:
        """Refusals for missing tools; must not change anything."""

    def produce(self, home: Path, output: Path, deadline: float) -> Path:
        """Prepare a complete footprint under ``output`` and return its directory."""

    def plan(self, footprint: Path, apps_root: Path, selected: tuple[str, ...]) -> list[AppPlan]:
        """The ordered applications for ``selected`` (all when empty), with dependencies."""

    def install(
        self, footprint: Path, apps_root: Path, names: tuple[str, ...], *, stage: bool,
        deadline: float, log: Path | None = None,
    ) -> None:
        """Stage, or stage and activate, exactly the named applications.

        Setup output goes to ``log`` (when given), never this process's stdout.
        """


class RealFootprints:
    """Acquisition, preparation and setup through the Manager's own entry points."""

    def __init__(self, repo: str | None = None, ref: str | None = None) -> None:
        self.repo = repo
        self.ref = ref

    def preflight(self, home: Path, prepared: bool) -> list[dict[str, Any]]:
        refusals: list[dict[str, Any]] = []
        if shutil.which("pwsh" if os.name == "nt" else "sh") is None:
            refusals.append({"step": "switch", "reason": "setup-shell-unavailable"})
        if prepared:
            return refusals
        if shutil.which("git") is None:
            refusals.append({"step": "stage", "reason": "stage-git-unavailable"})
        try:
            from .runtime_source_prepare import preparer

            preparer()
        except Exception as error:  # noqa: BLE001 - any failure means no producer
            refusals.append({"step": "stage", "reason": "stage-preparer-unavailable",
                             "detail": str(error)})
        return refusals

    def produce(self, home: Path, output: Path, deadline: float) -> Path:
        from . import source_config, update_auth
        from .runtime_application_update import _acquisition_root, _selection
        from .runtime_source import acquire
        from .runtime_source_prepare import prepare_footprint, preparer

        manager = home / ".worktree-manager"
        repo = self.repo or source_config.resolved_repo(manager)
        selection = _selection(
            source_config.absolute_local_source(repo), self.ref or source_config.resolved_ref(manager),
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        environment = update_auth.environment(selection.repo, cwd=output.parent)
        with _acquisition_root(output.parent, disposable=True) as root, acquire(
            selection, root=root, environment=environment, deadline=deadline, compact=True,
        ) as resolved:
            return prepare_footprint(
                preparer(), resolved, output, deadline=deadline, environment=environment,
                applications=footprint_applications(home),
            )

    def plan(self, footprint: Path, apps_root: Path, selected: tuple[str, ...]) -> list[AppPlan]:
        from . import application_footprints

        return [
            AppPlan(app.name, app.version, tuple(json.loads(app.declaration).get("commands", ())))
            for app in application_footprints.plan(footprint, apps_root, selected=selected)
        ]

    def install(
        self, footprint: Path, apps_root: Path, names: tuple[str, ...], *, stage: bool,
        deadline: float, log: Path | None = None,
    ) -> None:
        from . import application_footprints

        if not names:
            return  # an empty selection plans every application, SSH carriers included
        applications = application_footprints.plan(footprint, apps_root, selected=names)
        # Setup inherits this environment; a root pinned by the hosting session
        # would route the incoming applications back to the outgoing footprint.
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(services.scrubbed_environment(saved))
        try:
            with _output_to(log):
                application_footprints.install(applications, stage=stage, deadline=deadline)
        finally:
            os.environ.clear()
            os.environ.update(saved)


@contextlib.contextmanager
def _output_to(log: Path | None) -> Iterator[None]:
    """Route printed setup records and output into ``log``: stdout carries one result."""
    if log is None:
        yield
        return
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8", errors="replace", newline="\n") as stream, \
            contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
        yield


def run_logged(argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path) -> int:
    """Run one lifecycle verb headless, appending its output to ``log``."""
    import agent_procutil

    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as stream:
        stream.write(f"$ {' '.join(argv)}\n".encode())
        stream.flush()
        try:
            completed = subprocess.run(
                list(argv), env=dict(env), stdin=subprocess.DEVNULL, stdout=stream,
                stderr=subprocess.STDOUT, timeout=timeout, check=False,
                **agent_procutil.no_window_kwargs(),
            )
        except subprocess.TimeoutExpired:
            return _TIMED_OUT
        except OSError as error:
            stream.write(f"{type(error).__name__}: {error}\n".encode())
            return _UNLAUNCHABLE
    return completed.returncode


def retire_other(root: Path) -> dict[str, Any]:
    """Retire the Manager daemon of the footprint other than ``root``'s."""
    from .mux_footprint_handoff import retire_outgoing

    return retire_outgoing(root)


def installed_apps(home: Path) -> list[str]:
    """Legacy applications with a selected version, never the SSH carriers."""
    return [
        app for app in states.APPLICATIONS
        if app not in states.SSH_CARRIERS and app not in states.SHARED_ROOTS
        and (home / f".{app}" / "current-version").is_file()
    ]


def footprint_applications(home: Path) -> tuple[str, ...]:
    """The applications a produced footprint must publish for this profile.

    The Manager and every installed legacy application. A companion sharing its host's
    root declares the host's root environment, which one footprint cannot plan twice,
    so the host alone carries that root's state.
    """
    return tuple(dict.fromkeys(["worktree-manager", *installed_apps(home)]))


class ReceiverSteps:
    """``Steps`` backed by footprint setup and each application's lifecycle verbs."""

    def __init__(
        self, *, footprint: Path | None = None, footprints: Footprints | None = None,
        runner: Runner = run_logged, retire: Retire = retire_other,
        service_timeout: float = SERVICE_TIMEOUT_S, stage_deadline: float = STAGE_DEADLINE_S,
        capture: sessions.Capture = sessions.run_captured,
    ) -> None:
        self.footprint = footprint
        self.footprints: Footprints = footprints or RealFootprints()
        self.runner = runner
        self.retire = retire
        self.capture = capture
        self.service_timeout = service_timeout
        self.stage_deadline = stage_deadline
        self.apps: list[AppPlan] = []
        self.stopped: list[str] = []
        # Services an earlier kept failure left down; a rollback's switch, and a keep
        # after it, start them beside the ones quiesce stopped.
        self.owed: list[str] = []
        self.started: list[str] = []
        self.activated = False
        self.incoming_snapshot: Path | None = None
        self.sessions: list[sessions.HostedSession] = []
        self.sessions_stopped: list[str] = []

    # -- planning -------------------------------------------------------------

    def _selection(self, home: Path, footprint: Path) -> tuple[list[AppPlan], list[dict[str, Any]]]:
        apps_root = states.suite_root(home) / "apps"
        available = {app.name for app in self.footprints.plan(footprint, apps_root, ())}
        installed = installed_apps(home)
        refusals: list[dict[str, Any]] = []
        missing = [app for app in installed if app not in available]
        if missing:
            refusals.append({
                "step": "stage", "reason": "stage-apps-missing", "apps": missing,
                "detail": "installed applications the footprint does not publish would keep "
                "writing legacy roots after the switch",
            })
        companions = [app for app in states.SHARED_ROOTS if services.launcher(home, app) is not None]
        if companions:
            refusals.append({
                "step": "stage", "reason": "stage-shared-root-companion", "apps": companions,
                "detail": "a companion sharing its host's legacy root cannot be staged beside "
                "the host and would keep writing the legacy root after the switch; "
                "uninstall it before migrating",
            })
        wanted = tuple(app for app in states.APPLICATIONS if app in available and app in installed)
        planned = self.footprints.plan(footprint, apps_root, wanted) if wanted else []
        carriers = [app.name for app in planned if app.name in states.SSH_CARRIERS]
        if carriers:
            refusals.append({"step": "stage", "reason": "stage-includes-ssh-carrier",
                             "apps": carriers})
        return planned, refusals

    def preflight(self, context: Context) -> list[dict[str, Any]]:
        home = context.home
        refusals: list[dict[str, Any]] = []
        if context.direction == FORWARD:
            refusals += self.footprints.preflight(home, self.footprint is not None)
            if self.footprint is not None and not self.footprint.is_dir():
                refusals.append({"step": "stage", "reason": "stage-footprint-missing",
                                 "path": str(self.footprint)})
            elif self.footprint is not None:
                try:
                    _planned, problems = self._selection(home, self.footprint)
                except (OSError, ValueError) as error:
                    problems = [{"step": "stage", "reason": "stage-footprint-invalid",
                                 "detail": f"{type(error).__name__}: {error}"}]
                refusals += problems
        else:
            applied = states.latest_applied(home)
            if applied is not None:
                folder = self._snapshot_dir(home, str(applied["migrationId"]))
                try:
                    if services.read_snapshot(folder) is None:
                        refusals.append({"step": "switch", "reason": "launcher-snapshot-missing",
                                         "path": str(folder)})
                except (OSError, ValueError) as error:
                    refusals.append({"step": "switch", "reason": "launcher-snapshot-invalid",
                                     "detail": f"{type(error).__name__}: {error}"})
        for app in services.services(context.holders):
            if services.launcher(home, app) is None:
                refusals.append({"step": "quiesce", "reason": "service-launcher-missing",
                                 "app": app})
        if context.manager_daemons and services.launcher(home, "worktree-manager") is None:
            refusals.append({"step": "switch", "reason": "manager-launcher-missing",
                             "detail": "the Manager daemon hand-off runs 'worktree-manager "
                             "mux-daemon ensure' through the global launcher"})
        return refusals

    @staticmethod
    def _snapshot_dir(home: Path, migration_id: str) -> Path:
        return states.migration_dir(home, migration_id) / "launchers"

    @staticmethod
    def _setup_log(context: Context) -> Path:
        return states.migration_dir(context.home, context.migration_id) / "setup.log"

    # -- lifecycle verbs ------------------------------------------------------

    def _verb(self, context: Context, app: str, verb: tuple[str, ...]) -> int:
        path = services.launcher(context.home, app)
        if path is None:
            raise RuntimeError(f"{app}: no global launcher for '{' '.join(verb)}'")
        log = states.migration_dir(context.home, context.migration_id) / "services.log"
        return self.runner(
            services.launcher_argv(path, verb), services.scrubbed_environment(),
            self.service_timeout, log,
        )

    def _stop(self, context: Context, apps: Sequence[str]) -> list[str]:
        """Stop ``apps`` in reverse start order; a failure keeps the confirmed stops in its partial."""
        done: list[str] = []
        order = [service.app for service in services.SERVICES]
        for app in sorted(set(apps), key=order.index, reverse=True):
            try:
                code = self._verb(context, app, services.service(app).stop)
            except Exception as error:  # noqa: BLE001 - the stops already confirmed must survive
                failure = f"{app} stop failed: {_failure(error)}"
                raise StepFailed([failure], {"stopped": list(done)}) from error
            if code not in (0, _NOT_RUNNING.get(app)):
                raise StepFailed([f"{app} stop exited {code}"], {"stopped": list(done)})
            done.append(app)
        return done

    def _attempt_start(self, context: Context, apps: Sequence[str]) -> tuple[list[str], list[str]]:
        """Start every app, continuing past failures: ``(started, failures)``."""
        done: list[str] = []
        failures: list[str] = []
        order = [service.app for service in services.SERVICES]
        for app in sorted(set(apps), key=order.index):
            self.started.append(app)
            try:
                code = self._verb(context, app, services.service(app).start)
            except Exception as error:  # noqa: BLE001 - every later service still starts
                failures.append(f"{app} start failed: {_failure(error)}")
                continue
            if code != 0:
                failures.append(f"{app} start exited {code}")
                continue
            done.append(app)
        return done, failures

    def _running(self, context: Context, roots: list[Path]) -> list[str]:
        found = processes.census(roots, **context.census_options(incoming=True))
        return list(services.services(found.holders))

    def _incoming_roots(self, context: Context) -> list[Path]:
        return context.census_roots(incoming=True)

    def _notes(self, apps: Sequence[str]) -> list[str]:
        return [note for app in apps if (note := services.service(app).note)]

    # -- steps ----------------------------------------------------------------

    def stage(self, context: Context) -> dict[str, Any]:
        if context.direction != FORWARD:
            return {"status": "not-applicable"}
        home = context.home
        deadline = time.monotonic() + self.stage_deadline
        footprint = self.footprint
        produced = footprint is None
        if footprint is None:
            output = states.migration_dir(home, context.migration_id) / "footprint-source"
            footprint = self.footprints.produce(home, output.absolute(), deadline)
            self.footprint = footprint
        planned, refusals = self._selection(home, footprint)
        if refusals:
            raise RuntimeError(f"stage refused: {json.dumps(refusals)}")
        self.apps = planned
        names = tuple(app.name for app in planned)
        self.footprints.install(
            footprint, states.suite_root(home) / "apps", names, stage=True, deadline=deadline,
            log=self._setup_log(context),
        )
        return {
            "status": "staged", "footprint": str(footprint), "produced": produced,
            "apps": [{"app": app.name, "version": app.version} for app in planned],
        }

    def _projects(self, context: Context) -> list[str]:
        return list(dict.fromkeys(
            root.app for root in context.state.roots if root.kind == "project"
        ))

    def _stop_sessions(self, context: Context) -> dict[str, Any]:
        """Record every hosted session of a migrated project, then stop each one."""
        home = context.home
        folder = states.migration_dir(home, context.migration_id)
        log = folder / "sessions.log"
        try:
            found, errors = sessions.discover(
                home, self._projects(context), context.owner_session, self.capture, log,
            )
        except sessions.ListUnsettled as error:
            # The list may still write project state, and the drain skips this
            # process's descendants: stop before any session or service is.
            raise StepFailed([str(error)], {
                "stopped": [], "waitingFor": [], "notes": [], "sessions": {
                    "found": [], "stopped": [], "unsettled": [], "listUnsettled": True,
                    "errors": [str(error)],
                },
            }) from error
        sessions.write_record(folder, found, errors=errors)
        # Recorded before any stop, so a later failure still relaunches what stopped.
        self.sessions = found
        results, failures = sessions.stop(home, found, self.capture, log)
        # Whether restart found and ended each session, for the receipt; every
        # relaunch is checked against its recorded conversation either way.
        self.sessions_stopped = [
            str(entry["worktreeId"]) for entry in results if entry.get("confirmed")
        ]
        unsettled = [str(entry["worktreeId"]) for entry in results if entry.get("unsettled")]
        hosted = {
            "found": [session.record() for session in found], "stopped": self.sessions_stopped,
            "unsettled": unsettled, "errors": errors + failures,
        }
        reasons = [str(entry["error"]) for entry in results if entry.get("unsettled")]
        try:
            sessions.write_record(folder, found, errors=errors, stopped=results)
        except OSError as failure:
            # The stops ran: their results still decide whether any session may be
            # relaunched while a stop could yet end it.
            raise StepFailed(
                [f"recording the session stops failed: {failure}", *reasons],
                {"stopped": [], "waitingFor": [], "notes": [], "sessions": hosted},
            ) from failure
        if unsettled:
            # A stop still running could end the session once it is relaunched, and
            # the drain skips this process's descendants: stop before any service does.
            raise StepFailed(reasons, {
                "stopped": [], "waitingFor": [], "notes": [], "sessions": hosted,
            })
        return hosted

    def quiesce(self, context: Context) -> dict[str, Any]:
        # Sessions first: a stopped session no longer restarts a service quiesce stops.
        hosted = self._stop_sessions(context)
        found = processes.census(context.census_roots(), **context.census_options())
        running = list(services.services(found.holders))
        # Recorded before each verb runs, so a failure still restarts what stopped.
        self.stopped = running
        waiting = [
            services.classify(process) for process in found.holders
            if services.service_for(process) is None
        ]
        try:
            stopped = self._stop(context, running)
        except StepFailed as error:
            done = error.partial["stopped"]
            error.partial.update({"waitingFor": waiting, "notes": self._notes(done),
                                  "sessions": hosted})
            raise
        return {"stopped": stopped, "waitingFor": waiting, "notes": self._notes(stopped),
                "sessions": hosted}

    def relaunch(self, context: Context, outcome: str) -> dict[str, Any]:
        """Resume every recorded session through the footprint now selected."""
        home = context.home
        log = states.migration_dir(home, context.migration_id) / "sessions.log"
        relaunched, failed = sessions.relaunch(
            home, self.sessions, self.capture, log, stopped=self.sessions_stopped,
            prompt=sessions.seed(context.migration_id, outcome),
        )
        result: dict[str, Any] = {"relaunched": relaunched, "failed": failed}
        if failed:
            raise StepFailed([
                f"{entry['worktreeId']}: {entry['error']} (resume with: {entry['manual']})"
                for entry in failed
            ], result)
        return result

    def switch(self, context: Context) -> dict[str, Any]:
        home = context.home
        folder = self._snapshot_dir(home, context.migration_id)
        # An earlier kept failure may have left services down; its journal names them,
        # and this switch (or a keep after it) owes them a start too.
        known = {service.app for service in services.SERVICES}
        self.owed = [
            app for app in states.owed_starts(
                home, forward=context.direction == FORWARD, current=context.migration_id,
            )
            if app in known and app not in self.stopped
        ]
        context.restart = list(self.owed)
        starting = [*self.stopped, *self.owed]
        if context.direction == FORWARD:
            commands = sorted({command for app in self.apps for command in app.commands})
            services.snapshot(home, commands, folder)
            self.activated = True
            names = tuple(app.name for app in self.apps)
            if self.footprint is None:
                raise RuntimeError("switch requires the staged footprint")
            self.footprints.install(
                self.footprint, states.suite_root(home) / "apps", names, stage=False,
                deadline=time.monotonic() + self.stage_deadline, log=self._setup_log(context),
            )
            result: dict[str, Any] = {"activated": list(names)}
        else:
            applied = states.latest_applied(home)
            if applied is None:
                raise RuntimeError("no applied migration recorded the legacy launchers")
            source = self._snapshot_dir(home, str(applied["migrationId"]))
            record = services.read_snapshot(source)
            if record is None:
                raise RuntimeError(f"launcher snapshot is missing: {source}")
            services.snapshot(home, record["commands"], folder)
            self.activated = True
            result = {"launchers": services.restore(home, record, source),
                      "manager": self._hand_off(context, home / ".worktree-manager")}
        if self.owed:
            result["restart"] = list(self.owed)
        result["started"], failures = self._attempt_start(context, starting)
        result["notes"] = self._notes(result["started"])
        if failures:
            raise StepFailed(failures, result)
        return result

    def _manager_root(self, context: Context, *, outgoing: bool) -> Path:
        """The Manager root of the outgoing (or incoming) side of this migration."""
        if (context.direction == FORWARD) == outgoing:
            return context.home / ".worktree-manager"
        return states.suite_root(context.home) / "apps" / "worktree-manager"

    def _hand_off(self, context: Context, manager: Path) -> dict[str, Any]:
        """Ensure ``manager``'s daemon through its launcher, then retire the other one.

        Needed when a Manager daemon ran before the migration, or when activating
        the incoming Manager may have retired the outgoing daemon in its place.
        """
        activated = any(app.name == "worktree-manager" for app in self.apps)
        if not context.manager_daemons and not activated:
            return {"status": "no-manager-daemon"}
        code = self._verb(context, "worktree-manager", ("mux-daemon", "ensure"))
        if code != 0:
            raise RuntimeError(f"worktree-manager mux-daemon ensure exited {code}")
        retired = self.retire(manager)
        if retired.get("outcome") == "not-selected":
            # The retirement guard acts only for the selected footprint's daemon.
            raise RuntimeError(f"Manager hand-off to {manager} ran while its footprint was "
                               "not selected")
        return {"ensured": str(manager), "retired": retired}

    def unswitch(self, context: Context) -> dict[str, Any]:
        """Put the outgoing launchers back before the selector returns to it.

        Stops the incoming services and waits for every incoming writer to exit,
        then restores the outgoing launchers. Any failure raises while the incoming
        side is still selected, so the caller keeps it rather than pairing the
        outgoing selector with incoming launchers. The Manager daemon is handed
        back by :meth:`restored`, once the selector names the outgoing side.
        """
        if not self.activated:
            return {"status": "nothing-switched"}
        home = context.home
        # Activation may itself start services, so stop every incoming one found running.
        running = set(self.started) | set(self._running(context, self._incoming_roots(context)))
        result: dict[str, Any] = {"stopped": self._stop(context, sorted(running))}
        # A stop is acknowledged before its server exits: nothing moves back to the
        # outgoing side, nor is its state compared, while an incoming writer remains.
        found = processes.drain(
            self._incoming_roots(context), timeout=context.drain_timeout,
            interval=context.drain_interval, **context.census_options(incoming=True),
        )
        if found.holders:
            result["waitingFor"] = [services.classify(process) for process in found.holders]
            pids = ", ".join(str(process.pid) for process in found.holders)
            raise StepFailed([f"incoming writers still running after their stop: {pids}"], result)
        folder = self._snapshot_dir(home, context.migration_id)
        record = services.read_snapshot(folder)
        if record is None:
            raise RuntimeError(f"launcher snapshot is missing: {folder}")
        # Recorded first, so keeping the incoming side can put its launchers back.
        incoming = states.migration_dir(home, context.migration_id) / "launchers-incoming"
        services.snapshot(home, record["commands"], incoming)
        self.incoming_snapshot = incoming
        result["launchers"] = services.restore(home, record, folder)
        self.activated = False
        return result

    def restored(self, context: Context) -> dict[str, Any]:
        """Hand the Manager daemon back once the selector names the outgoing side again.

        The outgoing daemon's retirement guard checks the selection, so handing off
        while the incoming side was still selected could retire the wrong daemon.
        """
        try:
            manager = self._hand_off(context, self._manager_root(context, outgoing=True))
        except Exception as error:  # noqa: BLE001 - reported as this step's error
            raise StepFailed([f"manager hand-off failed: {_failure(error)}"], {}) from error
        return {"manager": manager}

    def _unqualified(self, context: Context) -> list[dict[str, Any]]:
        """Why the incoming footprint cannot run yet: incomplete or mixed with the outgoing.

        A partial activation leaves some outgoing launchers in place, so services started
        through them would write outgoing state while the incoming selector stands.
        """
        try:
            problems = self.verify(context)
            if context.direction == FORWARD:
                record = services.read_snapshot(
                    self._snapshot_dir(context.home, context.migration_id),
                )
                if record is not None:
                    problems += [
                        {"reason": "launcher-still-outgoing", "name": name}
                        for name in services.unchanged(context.home, record)
                    ]
        except Exception as error:  # noqa: BLE001 - an unreadable footprint never qualifies
            return [{"reason": "qualification-failed", "detail": _failure(error)}]
        return problems

    def keep(self, context: Context) -> dict[str, Any]:
        """The incoming footprint stays selected after a failed switch: run its services.

        A partial unswitch may have restored outgoing launchers first, so those are
        put back on the incoming side before anything starts. Nothing starts,
        and the Manager is not handed off, unless the incoming footprint qualifies:
        an incomplete one leaves every service stopped with the recovery to run.
        """
        result: dict[str, Any] = {}
        failures: list[str] = []
        if self.incoming_snapshot is not None:
            try:
                record = services.read_snapshot(self.incoming_snapshot)
                if record is None:
                    raise RuntimeError(f"launcher snapshot is missing: {self.incoming_snapshot}")
                result["launchers"] = services.restore(
                    context.home, record, self.incoming_snapshot,
                )
            except Exception as error:  # noqa: BLE001 - nothing may start on mixed launchers
                raise StepFailed(
                    [_failure(error), "services not started: the incoming launchers could "
                     "not be restored"], result,
                ) from error
        problems = self._unqualified(context)
        if problems:
            result["started"] = []
            result["unqualified"] = problems
            recovery = "--rollback" if context.direction == FORWARD else "--apply"
            raise StepFailed([
                "services left stopped: the incoming footprint is not complete: "
                f"{json.dumps(problems)}",
                "to return to the outgoing footprint, run 'worktree-manager footprint "
                f"migrate {recovery} --detach'",
            ], result)
        if self.incoming_snapshot is not None:
            try:
                result["manager"] = self._hand_off(
                    context, self._manager_root(context, outgoing=False),
                )
            except Exception as error:  # noqa: BLE001 - the services still start
                failures.append(f"manager hand-off failed: {_failure(error)}")
        result["started"], started_failures = self._attempt_start(
            context, [*self.stopped, *self.owed],
        )
        failures += started_failures
        if failures:
            raise StepFailed(failures, result)
        return result

    def resume(self, context: Context) -> dict[str, Any]:
        """Restart what quiesce stopped; ``unswitch`` already restored the launchers."""
        if self.activated:
            raise RuntimeError("the incoming launchers are still in place; services not started")
        started, failures = self._attempt_start(context, self.stopped)
        if failures:
            raise StepFailed(failures, {"started": started})
        return {"started": started}

    def verify(self, context: Context) -> list[dict[str, Any]]:
        home = context.home
        problems: list[dict[str, Any]] = []
        if context.direction == FORWARD:
            apps_root = states.suite_root(home) / "apps"
            for app in self.apps:
                current = apps_root / app.name / "current-version"
                selected = current.read_text(encoding="utf-8").strip() if current.is_file() else None
                if selected != app.version:
                    problems.append({"reason": "app-not-activated", "app": app.name,
                                     "expected": app.version, "selected": selected})
                problems += [
                    {"reason": "launcher-missing", "app": app.name, "command": command}
                    for command in app.commands if services.launcher(home, command) is None
                ]
            return problems
        applied = states.latest_applied(home)
        record = None if applied is None else services.read_snapshot(
            self._snapshot_dir(home, str(applied["migrationId"])),
        )
        if record is None:
            return [{"reason": "launcher-snapshot-missing"}]
        return [
            {"reason": "launcher-not-restored", "name": name}
            for name in services.differences(home, record)
        ]
