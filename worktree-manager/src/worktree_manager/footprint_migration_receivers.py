"""The real step receivers ``footprint migrate`` drives.

Stage prepares the app footprint, either from an explicit prepared footprint or
by acquiring a source and preparing it, and stages every installed application
into ``apps/``. Quiesce stops each running service through its global
launcher's declared stop verb; other holders are named operator steps that the
drain waits for. Switch snapshots the launchers, activates the staged
applications (setup rewrites the launchers, and Manager activation retires the
outgoing Manager daemon) and starts the stopped services through the incoming
launchers. Activation defers dispatch supervisors and the Bridge daemon, which
undoing a failed switch could not stop, and stage refuses a footprint whose
applications would not defer them. A rollback restores the launchers the
applied migration recorded, ensures the legacy Manager daemon, retires the
app-footprint one and starts the services, plus any a kept failure of that
migration left stopped. Undo after a
failed switch stops what the switch started and puts the outgoing launchers back
while the incoming side is still selected, so a failure there keeps the incoming
footprint whole; once the selector is back, the Manager daemon is handed back
under that selection and resume restarts services. A failed stop reports the
stops it confirmed. Starting services always tries every one and reports every
failure together, so one failing service never leaves the others stopped.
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

from . import footprint_migration_lifecycle as lifecycle
from . import footprint_migration_monitor as monitors
from . import footprint_migration_processes as processes
from . import footprint_migration_registrations as registrations_mod
from . import footprint_migration_services as services
from . import footprint_migration_state as states

if TYPE_CHECKING:
    from .footprint_migration import Context

FORWARD = "legacy-to-new"
# Preparation accepts at most two hours; activation and setup share the rest.
STAGE_DEADLINE_S = 7000.0
SERVICE_TIMEOUT_S = 300.0
_NOT_RUNNING = {"agent-vault": 1}
_TIMED_OUT, _UNLAUNCHABLE = 124, 127
DEFERRED = (
    "activation started no dispatch supervisor or Bridge daemon: start the supervisor again "
    "after the migration; the Bridge daemon starts on its first use"
)

Runner = Callable[[Sequence[str], Mapping[str, str], float, Path], int]
Retire = Callable[[Path], dict[str, Any]]
Monitor = Callable[[Sequence[Path], Sequence[processes.ProcessInfo], float], list[dict[str, Any]]]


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

    def produce(
        self, home: Path, output: Path, deadline: float, *,
        running_apps: Sequence[str] = (),
    ) -> Path:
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
        from . import promoted_footprint

        refusals: list[dict[str, Any]] = []
        if shutil.which("pwsh" if os.name == "nt" else "sh") is None:
            refusals.append({"step": "switch", "reason": "setup-shell-unavailable"})
        if prepared:
            return refusals
        override_kind: str | None = None
        try:
            override = promoted_footprint.resolve_promoted_footprint_override(
                root=home / ".copilot-extensions",
            )
            if override is not None:
                override_kind = str(override[1]["kind"])
        except promoted_footprint.PromotedFootprintError as error:
            refusals.append({
                "step": "stage", "reason": "stage-promoted-footprint-override-invalid",
                "detail": str(error),
            })
            override_kind = "invalid"
        if override_kind not in {"local-promotion", "invalid"} and shutil.which("git") is None:
            refusals.append({"step": "stage", "reason": "stage-git-unavailable"})
        try:
            from .runtime_source_prepare import preparer

            preparer()
        except Exception as error:  # noqa: BLE001 - any failure means no producer
            refusals.append({"step": "stage", "reason": "stage-preparer-unavailable",
                             "detail": str(error)})
        return refusals

    def produce(
        self, home: Path, output: Path, deadline: float, *,
        running_apps: Sequence[str] = (),
    ) -> Path:
        from . import promoted_footprint, source_config, update_auth
        from .runtime_application_update import _acquisition_root, _selection
        from .runtime_source import acquire
        from .runtime_source_config import RuntimeSource
        from .runtime_source_prepare import (
            prepare_footprint, prepare_local_footprint, preparer,
            resolve_leased_promoted_override,
        )

        output.parent.mkdir(parents=True, exist_ok=True)
        apps = footprint_applications(home)
        extras = lifecycle.footprint_extras(home, apps, running_apps=running_apps) or None
        tool = preparer()
        with resolve_leased_promoted_override(
            tool, root=home / ".copilot-extensions", deadline=deadline,
        ) as leased_override:
            if leased_override is not None and leased_override[1]["kind"] == "local-promotion":
                _folder, metadata, leased_target = leased_override
                commit = metadata["manifest"]["source_commit"]
                if extras:
                    return prepare_local_footprint(
                        tool, leased_target, output, commit=commit, deadline=deadline,
                        applications=apps, extras=extras,
                    )
                return prepare_local_footprint(
                    tool, leased_target, output, commit=commit, deadline=deadline, applications=apps,
                )
            if leased_override is not None:
                folder, metadata, _target = leased_override
                selection = RuntimeSource("exact", repo=str(folder), ref=metadata["commit"])
            else:
                manager = home / ".worktree-manager"
                repo = self.repo or source_config.resolved_repo(manager)
                selection = _selection(
                    source_config.absolute_local_source(repo), self.ref or source_config.resolved_ref(manager),
                )
            environment = update_auth.environment(selection.repo, cwd=output.parent)
            with _acquisition_root(output.parent, disposable=True) as root, acquire(
                selection, root=root, environment=environment, deadline=deadline, compact=True,
            ) as resolved:
                promoted_footprint.validate_promoted_commit(
                    resolved.checkout, resolved.commit, deadline=deadline,
                )
                return prepare_footprint(
                    tool, resolved, output, deadline=deadline, environment=environment,
                    applications=apps, extras=extras,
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
        # Each deferral reaches only its own application's activation setup.
        activation = None if stage else lifecycle.ACTIVATION_DEFERRALS
        try:
            with _output_to(log):
                application_footprints.install(
                    applications, stage=stage, deadline=deadline, activation=activation,
                )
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
    """Run one lifecycle verb headless, appending its output and exit code to ``log``."""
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
            stream.write(f"-> timeout ({timeout}s), exit {_TIMED_OUT}\n".encode())
            return _TIMED_OUT
        except OSError as error:
            stream.write(f"{type(error).__name__}: {error}\n-> exit {_UNLAUNCHABLE}\n".encode())
            return _UNLAUNCHABLE
        stream.write(f"-> exit {completed.returncode}\n".encode())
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
        monitor: Monitor = monitors.retire, monitor_grace: float = monitors.GRACE_S,
        registrations: registrations_mod.Backend | None = None,
    ) -> None:
        self.footprint = footprint
        self.footprints: Footprints = footprints or RealFootprints()
        self.runner = runner
        self.retire = retire
        self.monitor = monitor
        self.monitor_grace = monitor_grace
        self.registrations = registrations
        self.service_timeout = service_timeout
        self.stage_deadline = stage_deadline
        self.apps: list[AppPlan] = []
        # Every stop quiesce confirmed, plus the one whose outcome a failure left unknown.
        self.stopped: list[str] = []
        # Global options a service's lifecycle verbs carry (the vault's configuration root).
        self.service_options: dict[str, tuple[str, ...]] = {}
        self.retired: list[dict[str, Any]] = []
        # Services an earlier kept failure left down; a rollback's switch, and a keep
        # after it, start them beside the ones quiesce stopped.
        self.owed: list[str] = []
        self.started: list[str] = []
        self.activated = False
        self.activation_failed = False
        self.incoming_snapshot: Path | None = None

    def _registrations(self, home: Path) -> registrations_mod.Registrations:
        backend = (
            self.registrations if self.registrations is not None
            else registrations_mod.host_backend(home)
        )
        return registrations_mod.Registrations(home, backend)

    @staticmethod
    def _sides(context: Context) -> tuple[str, str]:
        if context.direction == FORWARD:
            return registrations_mod.LEGACY, registrations_mod.NEW
        return registrations_mod.NEW, registrations_mod.LEGACY

    def describe(self, context: Context) -> dict[str, Any]:
        return self._registrations(context.home).describe()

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
                    planned, problems = self._selection(home, self.footprint)
                except (OSError, ValueError) as error:
                    planned, problems = [], [{"step": "stage", "reason": "stage-footprint-invalid",
                                              "detail": f"{type(error).__name__}: {error}"}]
                refusals += problems
                planned_names = [app.name for app in planned]
                refusals += lifecycle.staged_refusals(
                    self.footprint, planned_names,
                    expected_extras=lifecycle.footprint_extras(
                        home, planned_names, running_apps=services.services(context.holders),
                    ),
                )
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
        running_apps = list(services.services(context.holders))
        for app in running_apps:
            if services.launcher(home, app) is None:
                refusals.append({"step": "quiesce", "reason": "service-launcher-missing",
                                 "app": app})
        owed_apps = states.owed_starts(
            home, forward=context.direction == FORWARD, current=context.migration_id,
        )
        gated = lifecycle.installed_gaps(
            home, [service.app for service in services.SERVICES],
            active_apps=[*running_apps, *owed_apps],
        )
        if gated:
            refusals.append({
                "step": "quiesce", "reason": "maintenance-admission-unsupported", "apps": gated,
                "detail": "these installed gates refuse the migration's own lifecycle verbs "
                "during its maintenance; update the applications first",
            })
        if context.manager_daemons and services.launcher(home, "worktree-manager") is None:
            refusals.append({"step": "switch", "reason": "manager-launcher-missing",
                             "detail": "the Manager daemon hand-off runs 'worktree-manager "
                             "mux-daemon ensure' through the global launcher"})
        _outgoing, incoming = self._sides(context)
        refusals += self._registrations(home).preflight_refusals(incoming)
        return refusals

    @staticmethod
    def _snapshot_dir(home: Path, migration_id: str) -> Path:
        return states.migration_dir(home, migration_id) / "launchers"

    @staticmethod
    def _setup_log(context: Context) -> Path:
        return states.migration_dir(context.home, context.migration_id) / "setup.log"

    # -- lifecycle verbs ------------------------------------------------------

    @staticmethod
    def _side(context: Context, *, outgoing: bool) -> str:
        return "legacy" if (context.direction == FORWARD) == outgoing else "new"

    def _verb(
        self, context: Context, app: str, verb: tuple[str, ...], *, side: str | None = None,
    ) -> int:
        if side is not None:
            path, pin_root = services.side_launcher(context.home, app, side)
            env = services.side_environment(
                services.scrubbed_environment(), context.home, app, side, pin_root=pin_root,
            )
        else:
            path = services.launcher(context.home, app)
            env = services.scrubbed_environment()
        if path is None:
            raise RuntimeError(f"{app}: no launcher for '{' '.join(verb)}'")
        log = states.migration_dir(context.home, context.migration_id) / "services.log"
        maintenance = getattr(context, "maintenance", None)
        token = maintenance.token if maintenance is not None else None
        # The token goes only into this child's environment: never argv, never the log.
        return self.runner(
            services.launcher_argv(path, verb),
            lifecycle.admitted_environment(env, token),
            self.service_timeout, log,
        )

    def _stop(
        self, context: Context, apps: Sequence[str],
        holders: Mapping[str, Sequence[processes.ProcessInfo]],
        attempted: list[str] | None = None, *, side: str | None = None,
        verify_exit: bool = False,
    ) -> list[str]:
        """Stop ``apps`` in reverse start order; a failure keeps the confirmed stops in its partial.

        An application without a stop verb (the status monitor) is retired here
        through ``holders``; one the monitor could not identify is left for the drain.
        Each app joins ``attempted`` just before its stop runs, so after a failure it
        holds the confirmed stops plus the one whose outcome is unknown, and never an
        app whose stop did not run.
        """
        done: list[str] = []
        order = [service.app for service in services.SERVICES]
        for app in sorted(set(apps), key=order.index, reverse=True):
            verb = services.service(app).stop
            if attempted is not None:
                attempted.append(app)
            partial = {"stopped": list(done), "uncertain": [app]}
            try:
                if not verb:
                    self._retire_holders(context, app, holders.get(app, ()))
                    done.append(app)
                    continue
                code = self._verb(context, app, (*self._options(app, holders), *verb), side=side)
            except StepFailed as error:
                error.partial.update(partial)
                raise
            except Exception as error:  # noqa: BLE001 - the stops already confirmed must survive
                raise StepFailed([f"{app} stop failed: {_failure(error)}"], partial) from error
            if code not in (0, _NOT_RUNNING.get(app)):
                raise StepFailed([f"{app} stop exited {code}"], partial)
            if verify_exit and holders.get(app):
                survivors = self._surviving_service(context, app, outgoing=(side == self._side(context, outgoing=True)))
                if survivors:
                    pids = ", ".join(str(pid) for pid in survivors)
                    raise StepFailed([f"{app} still running after stop: {pids}"], partial)
            done.append(app)
        return done

    def _surviving_service(self, context: Context, app: str, *, outgoing: bool) -> list[int]:
        """Return PIDs of ``app`` still running on ``outgoing``/incoming after its stop."""
        incoming = not outgoing
        deadline = time.monotonic() + context.drain_timeout
        while True:
            found = processes.census(
                context.census_roots(incoming=incoming), **context.census_options(incoming=incoming),
            )
            still = [process.pid for process in services.services(found.holders).get(app, ())]
            if not still or time.monotonic() >= deadline:
                return still
            time.sleep(context.drain_interval)

    def _options(
        self, app: str, holders: Mapping[str, Sequence[processes.ProcessInfo]],
    ) -> tuple[str, ...]:
        """The global options ``app``'s stop carries: what its running process names first.

        The vault's runtime gate refuses ``stop`` outside its configuration root as
        it does ``start``, so a stop carries the root the stopped process ran with,
        or the one quiesce recorded when that process is no longer found.
        """
        if app == "agent-vault" and holders.get(app):
            return lifecycle.configuration_prefix(holders[app])
        return self.service_options.get(app, ())

    def _retire_holders(
        self, context: Context, app: str, holders: Sequence[processes.ProcessInfo],
    ) -> None:
        roots = [context.home / f".{app}", states.suite_root(context.home) / "apps" / app]
        records = self.monitor(roots, list(holders), self.monitor_grace)
        self.retired.extend(records)
        running = [
            str(record["pid"]) for record in records
            if not record["exited"] and record["method"] != "identity-unavailable"
        ]
        if running:
            raise StepFailed([f"{app} did not retire: {', '.join(running)}"], {})

    @staticmethod
    def _log_tail(log: Path, offset: int) -> str:
        try:
            with log.open("rb") as handle:
                handle.seek(offset)
                return handle.read().decode("utf-8", errors="replace")
        except OSError:
            return ""

    def _attempt_start(
        self, context: Context, apps: Sequence[str], *, side: str | None = None,
    ) -> tuple[list[str], list[str], list[str]]:
        """Start every app, continuing past failures: ``(started, failures, advice)``."""
        done: list[str] = []
        failures: list[str] = []
        advice: list[str] = []
        order = [service.app for service in services.SERVICES]
        log = states.migration_dir(context.home, context.migration_id) / "services.log"
        for app in sorted(set(apps), key=order.index):
            self.started.append(app)
            options = self.service_options.get(app, ())
            verb = (*options, *services.service(app).start)
            offset = log.stat().st_size if log.is_file() else 0
            try:
                code = self._verb(context, app, verb, side=side)
            except Exception as error:  # noqa: BLE001 - every later service still starts
                failures.append(f"{app} start failed: {_failure(error)}")
                continue
            if code != 0:
                if app == "agent-vault":
                    tail = self._log_tail(log, offset).lower()
                    confirmed_inactive = code == 2 and "agent vault is inactive" in tail
                    missing_context = (
                        code == 3 and not options
                        and (app not in self.stopped or "repository context is missing" in tail)
                    )
                    if confirmed_inactive or missing_context:
                        # Confirmed skipped attempt: remove from self.started so unswitch
                        # does not later attempt to stop a vault that never started.
                        self.started.pop()
                        if confirmed_inactive:
                            reason = "exit 2: runtime not opted in"
                        elif app not in self.stopped:
                            reason = "exit 3: configuration root unavailable for owed vault"
                        else:
                            reason = "exit 3: repository context unavailable without --configuration-root"
                        advice.append(
                            f"agent-vault start skipped ({reason}); start it manually if needed"
                        )
                        continue
                failures.append(f"{app} start exited {code}")
                continue
            done.append(app)
        return done, failures, advice

    def _running(
        self, context: Context, roots: list[Path],
    ) -> dict[str, list[processes.ProcessInfo]]:
        found = processes.census(roots, **context.census_options(incoming=True))
        return services.services(found.holders)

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
        running = tuple(services.services(context.holders))
        if footprint is None:
            output = states.migration_dir(home, context.migration_id) / "footprint-source"
            footprint = self.footprints.produce(
                home, output.absolute(), deadline, running_apps=running,
            )
            self.footprint = footprint
        planned, refusals = self._selection(home, footprint)
        planned_names = [app.name for app in planned]
        refusals += lifecycle.staged_refusals(
            footprint, planned_names,
            expected_extras=lifecycle.footprint_extras(
                home, planned_names, running_apps=running,
            ),
        )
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

    def quiesce(self, context: Context) -> dict[str, Any]:
        found = processes.census(context.census_roots(), **context.census_options())
        holders = services.services(found.holders)
        running = list(holders)
        # Filled as each stop runs, so a failure restarts only what may have stopped.
        self.stopped = []
        self.retired = []
        outgoing, _incoming = self._sides(context)
        held_regs = self._registrations(context.home).hold(context.migration_id, outgoing)
        vault = lifecycle.configuration_prefix(holders.get("agent-vault", ()))
        if vault:
            self.service_options["agent-vault"] = vault
            context.restart_options["agent-vault"] = list(vault)
        waiting = [
            services.classify(process, home=context.home, migrated_roots=(*context.state.legacy_roots(), *context.state.new_roots(), context.suite), cache=context.hosted_cache) for process in found.holders
            if services.service_for(process) is None
        ]
        try:
            stopped = self._stop(
                context, running, holders, self.stopped,
                side=self._side(context, outgoing=True), verify_exit=True,
            )
        except StepFailed as error:
            done = error.partial["stopped"]
            error.partial.update({
                "waitingFor": [*waiting, *self._unretired(holders)], "notes": self._notes(done),
            })
            if held_regs["held"]:
                error.partial["registrations"] = held_regs
            if self.retired:
                error.partial["retired"] = list(self.retired)
            raise
        result: dict[str, Any] = {
            "stopped": stopped, "waitingFor": [*waiting, *self._unretired(holders)],
            "notes": self._notes(stopped),
        }
        if held_regs["held"]:
            result["registrations"] = held_regs
        if self.retired:
            result["retired"] = list(self.retired)
        return result

    def _unretired(
        self, holders: Mapping[str, Sequence[processes.ProcessInfo]],
    ) -> list[dict[str, Any]]:
        """Holders the monitor could not identify: the drain waits for them."""
        skipped = {
            record["pid"] for record in self.retired if record["method"] == "identity-unavailable"
        }
        return [
            services.classify(process) for found in holders.values() for process in found
            if process.pid in skipped
        ]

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
        owed_opts = states.owed_start_options(
            home, forward=context.direction == FORWARD, current=context.migration_id,
        )
        for app, opts in owed_opts.items():
            if app not in self.owed or not opts:
                continue
            if app not in self.service_options:
                self.service_options[app] = opts
            if app not in context.restart_options:
                context.restart_options[app] = list(opts)
        context.restart = list(self.owed)
        starting = [*self.stopped, *self.owed]
        if context.direction == FORWARD:
            commands = sorted({command for app in self.apps for command in app.commands})
            services.snapshot(home, commands, folder)
            self.activated = True
            self.activation_failed = True
            names = tuple(app.name for app in self.apps)
            if self.footprint is None:
                raise RuntimeError("switch requires the staged footprint")
            self.footprints.install(
                self.footprint, states.suite_root(home) / "apps", names, stage=False,
                deadline=time.monotonic() + self.stage_deadline, log=self._setup_log(context),
            )
            self.activation_failed = False
            result: dict[str, Any] = {"activated": list(names), "deferred": DEFERRED}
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
            result = {
                "launchers": services.restore(home, record, source),
                "manager": self._hand_off(
                    context, home / ".worktree-manager",
                    side=self._side(context, outgoing=False),
                ),
            }
        if self.owed:
            result["restart"] = list(self.owed)
        _outgoing, incoming = self._sides(context)
        reg_result, reg_errors = self._registrations(home).align(context.migration_id, incoming)
        if any(reg_result.values()):
            result["registrations"] = reg_result
        result["started"], failures, advice = self._attempt_start(
            context, starting, side=self._side(context, outgoing=False),
        )
        result["notes"] = [*self._notes(result["started"]), *advice]
        failures = [*reg_errors, *failures]
        if failures:
            raise StepFailed(failures, result)
        return result

    def _manager_root(self, context: Context, *, outgoing: bool) -> Path:
        """The Manager root of the outgoing (or incoming) side of this migration."""
        if (context.direction == FORWARD) == outgoing:
            return context.home / ".worktree-manager"
        return states.suite_root(context.home) / "apps" / "worktree-manager"

    def _hand_off(
        self, context: Context, manager: Path, *, side: str | None = None,
    ) -> dict[str, Any]:
        """Ensure ``manager``'s daemon through its launcher, then retire the other one.

        Needed when a Manager daemon ran before the migration, or when activating
        the incoming Manager may have retired the outgoing daemon in its place.
        """
        activated = any(app.name == "worktree-manager" for app in self.apps)
        if not context.manager_daemons and not activated:
            return {"status": "no-manager-daemon"}
        code = self._verb(context, "worktree-manager", ("mux-daemon", "ensure"), side=side)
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
        outgoing, _incoming = self._sides(context)
        held_regs = self._registrations(home).hold(context.migration_id, outgoing)
        # Activation may itself start services, so stop every incoming one found running.
        incoming = self._running(context, self._incoming_roots(context))
        running = set(self.started) | set(incoming)
        result: dict[str, Any] = {
            "stopped": self._stop(
                context, sorted(running), incoming, side=self._side(context, outgoing=False),
            ),
        }
        if held_regs["held"]:
            result["registrations"] = held_regs
        # A stop is acknowledged before its server exits: nothing moves back to the
        # outgoing side, nor is its state compared, while an incoming writer remains.
        found = processes.drain(
            self._incoming_roots(context), timeout=context.drain_timeout,
            interval=context.drain_interval, **context.census_options(incoming=True),
        )
        if found.holders:
            result["waitingFor"] = [services.classify(process, home=home, migrated_roots=(*context.state.legacy_roots(), *context.state.new_roots(), context.suite), cache=context.hosted_cache) for process in found.holders]
            pids = ", ".join(str(process.pid) for process in found.holders)
            raise StepFailed([f"incoming writers still running after their stop: {pids}"], result)
        folder = self._snapshot_dir(home, context.migration_id)
        record = services.read_snapshot(folder)
        if record is None:
            raise RuntimeError(f"launcher snapshot is missing: {folder}")
        # Recorded first, so keeping the incoming side can put its launchers back.
        incoming_dir = states.migration_dir(home, context.migration_id) / "launchers-incoming"
        services.snapshot(home, record["commands"], incoming_dir)
        self.incoming_snapshot = incoming_dir
        result["launchers"] = services.restore(home, record, folder)
        self.activated = False
        return result

    def restored(self, context: Context) -> dict[str, Any]:
        """Hand the Manager daemon back once the selector names the outgoing side again.

        The outgoing daemon's retirement guard checks the selection, so handing off
        while the incoming side was still selected could retire the wrong daemon.
        """
        try:
            manager = self._hand_off(
                context, self._manager_root(context, outgoing=True),
                side=self._side(context, outgoing=True),
            )
        except Exception as error:  # noqa: BLE001 - reported as this step's error
            raise StepFailed([f"manager hand-off failed: {_failure(error)}"], {}) from error
        return {"manager": manager}

    def _unqualified(self, context: Context) -> list[dict[str, Any]]:
        """Why the incoming footprint cannot run yet: incomplete or mixed with the outgoing.

        A partial activation leaves some outgoing launchers in place, so services started
        through them would write outgoing state while the incoming selector stands.
        Likewise, an activation callback failure can leave launchers and ``current-version``
        markers written without completing setup; ``keep()`` must not treat publication
        alone as a qualified activation attempt.
        """
        try:
            problems = self.verify(context)
            if context.direction == FORWARD:
                if self.activation_failed:
                    problems.append({
                        "reason": "activation-incomplete",
                        "detail": "forward application activation did not complete in this migration attempt",
                    })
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
                    side=self._side(context, outgoing=False),
                )
            except Exception as error:  # noqa: BLE001 - the services still start
                failures.append(f"manager hand-off failed: {_failure(error)}")
        _outgoing, incoming = self._sides(context)
        try:
            reg_result, reg_errors = self._registrations(context.home).align(
                context.migration_id, incoming,
            )
            if any(reg_result.values()):
                result["registrations"] = reg_result
            failures += reg_errors
        except Exception as error:  # noqa: BLE001 - the services still start on the kept side
            failures.append(f"registration alignment failed: {_failure(error)}")
        result["started"], started_failures, advice = self._attempt_start(
            context, [*self.stopped, *self.owed], side=self._side(context, outgoing=False),
        )
        if advice:
            result["notes"] = [*self._notes(result["started"]), *advice]
        failures += started_failures
        if failures:
            raise StepFailed(failures, result)
        return result

    def resume(self, context: Context) -> dict[str, Any]:
        """Restart what quiesce stopped; ``unswitch`` already restored the launchers."""
        if self.activated:
            raise RuntimeError("the incoming launchers are still in place; services not started")
        outgoing, _incoming = self._sides(context)
        result: dict[str, Any] = {}
        failures: list[str] = []
        try:
            reg_result, reg_errors = self._registrations(context.home).align(
                context.migration_id, outgoing,
            )
            if any(reg_result.values()):
                result["registrations"] = reg_result
            failures += reg_errors
        except Exception as error:  # noqa: BLE001 - services still restart
            failures.append(f"registration alignment failed: {_failure(error)}")
        started, start_failures, advice = self._attempt_start(
            context, self.stopped, side=self._side(context, outgoing=True),
        )
        result["started"] = started
        if advice:
            result["notes"] = advice
        failures += start_failures
        if failures:
            raise StepFailed(failures, result)
        return result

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
