"""Step receivers for ``footprint migrate`` (stage, quiesce, switch, rollback, keep, resume, restore_deferred).

Stage prepares/stages ``apps/``; quiesce stops running services; switch snapshots
launchers, activates apps, and starts services; undo/rollback restore outgoing
launchers and services; restore_deferred starts restore-only services after
maintenance releases.
"""

from __future__ import annotations

import json
import shutil as shutil  # noqa: F401 - preserved for tests patching receivers.shutil.which
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_procutil.owned_process import OwnedCleanupError

from . import footprint_migration_lifecycle as lifecycle
from . import footprint_migration_monitor as monitors
from . import footprint_migration_preflight as preflight_mod
from . import footprint_migration_processes as processes
from . import footprint_migration_registration_backends as registration_backends
from . import footprint_migration_registrations as registrations_mod
from . import footprint_migration_services as services
from . import footprint_migration_state as states
from . import footprint_named_supervisor_autostart as named_supervisor
from . import windows_logon_startup
from .footprint_migration_footprints import (
    SERVICE_TIMEOUT_S as SERVICE_TIMEOUT_S,
    STAGE_DEADLINE_S as STAGE_DEADLINE_S,
    AppPlan as AppPlan,
    Footprints as Footprints,
    Monitor as Monitor,
    RealFootprints as RealFootprints,
    Retire as Retire,
    Runner as Runner,
    StepFailed as StepFailed,
    _TIMED_OUT as _TIMED_OUT,
    _UNLAUNCHABLE as _UNLAUNCHABLE,
    _failure as _failure,
    _output_to as _output_to,
    footprint_applications as footprint_applications,
    installed_apps as installed_apps,
    refresh_promoted_overlays as _refresh_promoted_overlays_default,
    retire_other as retire_other,
    run_logged as run_logged,
)

OverlayRefresher = Callable[[Path, str, Path], dict[str, Any]]

if TYPE_CHECKING:
    from .footprint_migration import Context

FORWARD = "legacy-to-new"
_NOT_RUNNING = {"agent-vault": 1}
DEFERRED = (
    "activation started no dispatch supervisor: start the supervisor again "
    "after the migration; agent-bridge is restored on completion or resume"
)


class ReceiverSteps:
    """``Steps`` backed by footprint setup and each application's lifecycle verbs."""

    def __init__(
        self, *, footprint: Path | None = None, footprints: Footprints | None = None,
        runner: Runner = run_logged, retire: Retire = retire_other,
        service_timeout: float = SERVICE_TIMEOUT_S, stage_deadline: float = STAGE_DEADLINE_S,
        monitor: Monitor = monitors.retire, monitor_grace: float = monitors.GRACE_S,
        registrations: registrations_mod.Backend | None = None,
        overlay_refresher: OverlayRefresher | None = None,
    ) -> None:
        self.footprint = footprint
        self.footprints: Footprints = footprints or RealFootprints()
        self.runner = runner
        self.retire = retire
        self.monitor = monitor
        self.monitor_grace = monitor_grace
        self.registrations = registrations
        self.overlay_refresher = overlay_refresher
        self.service_timeout = service_timeout
        self.stage_deadline = stage_deadline
        self.apps: list[AppPlan] = []
        self.stopped: list[str] = []
        self.service_options: dict[str, tuple[str, ...]] = {}
        self.retired: list[dict[str, Any]] = []
        self.owed: list[str] = []
        self.started: list[str] = []
        self._incoming_start_blocked: bool = False
        self._lifecycle_cleanup: OwnedCleanupError | None = None
        self.activated = False
        self.activation_failed = False
        self.incoming_snapshot: Path | None = None

    def _registrations(self, home: Path) -> registrations_mod.Registrations:
        backend = (
            self.registrations if self.registrations is not None
            else registrations_mod.host_backend(home)
        )
        return registrations_mod.Registrations(home, backend)

    def _reconcile_windows_logon(
        self, context: Context, incoming: str,
    ) -> dict[str, Any] | None:
        if incoming != registrations_mod.NEW:
            return None
        backend = (
            self.registrations if self.registrations is not None
            else registrations_mod.host_backend(context.home)
        )
        if not isinstance(backend, registration_backends.WindowsBackend):
            return None
        return windows_logon_startup.reconcile(
            context.home,
            backend=backend,
            migration_id=context.migration_id,
            vault_options=self.service_options.get("agent-vault", ()),
        )

    def _reconcile_named_supervisors(
        self, context: Context, incoming: str, result: dict[str, Any],
    ) -> list[str]:
        if incoming != registrations_mod.NEW:
            return []
        backend = self._registrations(context.home).backend
        if not isinstance(backend, registration_backends.SystemdBackend):
            return []
        try:
            report = named_supervisor.reconcile(
                context.home, backend=backend, migration_id=context.migration_id,
            )
        except OwnedCleanupError as error:
            self._lifecycle_cleanup = error
            context.uncertain = "lifecycle-cleanup-unconfirmed"
            setattr(error, "partial", result)
            raise
        if any(report.values()):
            result["namedSupervisorAutostart"] = report
        return report["errors"]

    @staticmethod
    def _sides(context: Context) -> tuple[str, str]:
        if context.direction == FORWARD:
            return registrations_mod.LEGACY, registrations_mod.NEW
        return registrations_mod.NEW, registrations_mod.LEGACY

    def describe(self, context: Context) -> dict[str, Any]:
        report = self._registrations(context.home).describe()
        if context.direction == FORWARD:
            extras = lifecycle.footprint_extras(
                context.home, installed_apps(context.home),
                running_apps=services.services(context.holders),
            )
            report["requiredApplicationExtras"] = {app: list(values) for app, values in extras.items()}
        return report

    # -- planning -------------------------------------------------------------

    @staticmethod
    def _chat_host_refusal(home: Path) -> list[dict[str, Any]]:
        if "agent-chat-service" not in installed_apps(home):
            return []
        return [{
            "step": "stage", "reason": "stage-chat-host-unqualified", "apps": ["agent-chat-service"],
            "detail": "the existing Chat installation has no qualified host migration; "
            "have its deployment owner validate a separate migration that preserves its hosting profile and data",
        }]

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
            refusals += self._chat_host_refusal(home)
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
            try:
                preflight_mod.require_legacy_dispatch_reader_boundary(home)
            except (OSError, RuntimeError) as error:
                refusals.append({"step": "switch", "reason": "dispatch-script-scope-reader",
                                 "detail": str(error)})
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
        forward = context.direction == FORWARD
        refusals += preflight_mod.host_preflight_refusals(
            home, context.state, forward=forward, staging_required=forward and self.footprint is None,
        )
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
        extra_env: Mapping[str, str] | None = None, admit_maintenance: bool = True,
        may_detach: bool = False,
    ) -> int:
        if self._lifecycle_cleanup is not None:
            raise self._lifecycle_cleanup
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
        if extra_env:
            env = {**env, **extra_env}
        log = states.migration_dir(context.home, context.migration_id) / "services.log"
        maintenance = getattr(context, "maintenance", None) if admit_maintenance else None
        token = maintenance.token if maintenance is not None else None
        argv = services.launcher_argv(path, verb)
        admitted_env = lifecycle.admitted_environment(env, token)
        try:
            if may_detach and self.runner is run_logged:
                return run_logged(argv, admitted_env, self.service_timeout, log, may_detach=True)
            return self.runner(argv, admitted_env, self.service_timeout, log)
        except OwnedCleanupError as error:
            self._lifecycle_cleanup = error
            context.uncertain = "lifecycle-cleanup-unconfirmed"
            raise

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
        order = services.service_order()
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
            except OwnedCleanupError as error:
                setattr(error, "partial", partial)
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
        deadline = time.monotonic() + context.drain_timeout
        while True:
            still = self._observe_service_pids(context, app, incoming=not outgoing)
            if not still or time.monotonic() >= deadline:
                return still
            time.sleep(context.drain_interval)

    @staticmethod
    def _observe_service_pids(context: Context, app: str, *, incoming: bool) -> list[int]:
        found = processes.census(
            context.census_roots(incoming=incoming), **context.census_options(incoming=incoming),
        )
        matches = services.service(app).matches
        return [process.pid for process in found.holders if matches(process)]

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
        admit_maintenance: bool = True, enclosing: Mapping[str, Any] | None = None,
        earlier_failures: Sequence[str] = (),
    ) -> tuple[list[str], list[str], list[str]]:
        """Start every app, continuing past failures: ``(started, failures, advice)``."""
        done: list[str] = []
        failures: list[str] = []
        advice: list[str] = []
        order = services.service_order()
        log = states.migration_dir(context.home, context.migration_id) / "services.log"

        def invoke(
            app: str, verb: tuple[str, ...], *, may_detach: bool = False,
            extra_env: Mapping[str, str] | None = None,
        ) -> int:
            try:
                return self._verb(
                    context, app, verb, side=side, admit_maintenance=admit_maintenance,
                    may_detach=may_detach, extra_env=extra_env,
                )
            except OwnedCleanupError as error:
                partial = getattr(error, "partial", None)
                setattr(error, "partial", {
                    **(enclosing or {}), **(partial if isinstance(partial, dict) else {}),
                    "started": list(done), "failures": [*earlier_failures, *failures],
                    "notes": [*self._notes(done), *advice],
                })
                raise

        for app in sorted(set(apps), key=order.index):
            self.started.append(app)
            entry = services.service(app)
            options = self.service_options.get(app, ())
            verb = (*options, *entry.start)
            offset = log.stat().st_size if log.is_file() else 0
            try:
                code = invoke(app, verb, may_detach=True)
            except OwnedCleanupError:
                raise
            except Exception as error:  # noqa: BLE001 - every later service still starts
                failures.append(f"{app} start failed: {_failure(error)}")
                continue
            if code == _TIMED_OUT:
                try:
                    pids = self._observe_service_pids(
                        context, app, incoming=side != self._side(context, outgoing=True),
                    )
                    observation = ", ".join(str(pid) for pid in pids) if pids else "none observed"
                except (OSError, RuntimeError, ValueError):
                    observation = "unknown"
                detail = f"{app} start exited {code}; selected-side service PIDs: {observation}"
                failures.append(detail)
                try:
                    with log.open("a", encoding="utf-8") as handle:
                        handle.write(detail + "\n")
                except OSError:
                    failures.append(f"{app} start timeout observation could not be written to services.log")
                continue
            if code != 0:
                if app == "agent-vault":
                    skip = lifecycle.vault_start_skip_reason(
                        code, options, app in self.stopped, self._log_tail(log, offset).lower(),
                    )
                    if skip is not None:
                        self.started.pop()
                        advice.append(f"agent-vault start skipped ({skip}); start it manually if needed")
                        continue
                failures.append(f"{app} start exited {code}")
                continue
            if entry.verify:
                vcode = invoke(app, (*options, *entry.verify), extra_env=dict(entry.verify_env))
                if vcode != 0:
                    self.started.pop()
                    failures.append(f"{app} readiness check exited {vcode}")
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
        if blocked := self._chat_host_refusal(home):
            raise StepFailed(["legacy Chat requires a separately qualified host migration"], {"refusals": blocked})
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
        except (StepFailed, OwnedCleanupError) as error:
            partial = getattr(error, "partial")
            done = partial["stopped"]
            partial.update({
                "waitingFor": [*waiting, *self._unretired(holders)], "notes": self._notes(done),
            })
            if held_regs["held"]:
                partial["registrations"] = held_regs
            if self.retired:
                partial["retired"] = list(self.retired)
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
        known = set(services.service_order())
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
            from ._promoted_user_settings_rollback import restore_user_marketplace_for_migration_rollback

            restored_launchers = services.restore(home, record, source)
            user_rb = restore_user_marketplace_for_migration_rollback(home, migration_id=context.migration_id)
            result = {
                "launchers": restored_launchers,
                "manager": self._hand_off(
                    context, home / ".worktree-manager",
                    side=self._side(context, outgoing=False),
                ),
            }
            if user_rb is not None:
                result["userGlobalRollback"] = user_rb
        if self.owed:
            result["restart"] = list(self.owed)
        _outgoing, incoming = self._sides(context)
        reg_result, reg_errors = self._registrations(home).align(context.migration_id, incoming)
        if any(reg_result.values()):
            result["registrations"] = reg_result
        logon_report = self._reconcile_windows_logon(context, incoming)
        if logon_report is not None:
            result["windowsLogonStartup"] = logon_report
            reg_errors = [*reg_errors, *(logon_report.get("errors") or ())]
        reg_errors += self._reconcile_named_supervisors(context, incoming, result)
        result["started"], failures, advice = self._attempt_start(
            context, starting, side=self._side(context, outgoing=False),
            enclosing=result, earlier_failures=reg_errors,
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
        code = self._verb(context, "worktree-manager", ("mux-daemon", "ensure"), side=side, may_detach=True)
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
        if outgoing == registrations_mod.LEGACY:
            preflight_mod.require_legacy_dispatch_reader_boundary(home)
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
        """Hand the Manager daemon back once the selector names the outgoing side again."""
        restamped: dict[str, Any] | None = None
        if context.direction != FORWARD:
            import os
            from ._promoted_user_settings_rollback import (
                reapply_user_marketplace_after_failed_rollback,
                rollback_undo_path,
            )

            if os.path.lexists(rollback_undo_path(states.suite_root(context.home))):
                restamped = reapply_user_marketplace_after_failed_rollback(
                    context.home, migration_id=context.migration_id,
                )
        try:
            manager = self._hand_off(
                context, self._manager_root(context, outgoing=True),
                side=self._side(context, outgoing=True),
            )
        except Exception as error:  # noqa: BLE001 - reported as this step's error
            raise StepFailed([f"manager hand-off failed: {_failure(error)}"], {}) from error
        out: dict[str, Any] = {"manager": manager}
        if restamped is not None:
            out["userGlobalRestamped"] = restamped
        return out

    def _unqualified(self, context: Context) -> list[dict[str, Any]]:
        """Why the incoming footprint cannot run yet: incomplete or mixed with the outgoing."""
        try:
            problems = self.verify(context)
            if context.direction == FORWARD:
                if self.activation_failed:
                    problems.append({
                        "reason": "activation-incomplete",
                        "detail": "forward activation did not complete in this attempt",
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
                self._incoming_start_blocked = True
                raise StepFailed(
                    [_failure(error), "services not started: the incoming launchers could "
                     "not be restored"], result,
                ) from error
        problems = self._unqualified(context)
        if problems:
            self._incoming_start_blocked = True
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
            except OwnedCleanupError as error:
                setattr(error, "partial", result)
                raise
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
            logon_report = self._reconcile_windows_logon(context, incoming)
            if logon_report is not None:
                result["windowsLogonStartup"] = logon_report
                failures += list(logon_report.get("errors") or ())
            failures += self._reconcile_named_supervisors(context, incoming, result)
        except OwnedCleanupError:
            raise
        except Exception as error:  # noqa: BLE001 - the services still start on the kept side
            failures.append(f"registration alignment failed: {_failure(error)}")
        result["started"], started_failures, advice = self._attempt_start(
            context, [*self.stopped, *self.owed], side=self._side(context, outgoing=False),
            enclosing=result, earlier_failures=failures,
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
            enclosing=result, earlier_failures=failures,
        )
        result["started"] = started
        if advice:
            result["notes"] = advice
        failures += start_failures
        if failures:
            raise StepFailed(failures, result)
        return result

    def restore_deferred(self, context: Context, *, outgoing: bool) -> dict[str, Any]:
        """Start restore-only services and refresh promoted overlays after maintenance releases."""
        if not outgoing and getattr(self, "_incoming_start_blocked", False):
            return {"started": [], "failures": [], "notes": ["deferred services left stopped: incoming footprint did not qualify"]}
        side = self._side(context, outgoing=outgoing)
        apps = services.restore_on_complete(context.home, self.apps, side=side, already=())
        started, failures, advice = self._attempt_start(context, apps, side=side, admit_maintenance=False)
        notes = list(advice)
        result: dict[str, Any] = {"started": started, "failures": failures, "notes": notes}
        from ._promoted_user_settings_rollback_undo import settle_rollback_undo

        retry_rs, undo_note = settle_rollback_undo(
            context.home, side=side, outgoing=outgoing, migration_id=context.migration_id,
        )
        if retry_rs is not None:
            result["userGlobalRestamped"] = retry_rs
        if undo_note is not None:
            notes.append(undo_note)
        if not outgoing and (self.overlay_refresher is not None or self.runner is run_logged):
            log = states.migration_dir(context.home, context.migration_id) / "services.log"
            try:
                if self.overlay_refresher is not None:
                    overlay_report = self.overlay_refresher(context.home, side, log)
                else:
                    overlay_report = _refresh_promoted_overlays_default(
                        context.home, side, log, timeout=self.service_timeout,
                    )
                result["promotedOverlays"] = overlay_report
                if overlay_report.get("status") not in ("ok", "skipped"):
                    user_rb = overlay_report.get("user_global_rollback")
                    if side == "legacy" and isinstance(user_rb, dict) and user_rb.get("status") not in ("ok", "unchanged"):
                        from ._promoted_user_settings_rollback import format_launcher_command, manager_launcher_supports_user_rollback

                        retained_mgr, side_specific = services.side_launcher(context.home, "worktree-manager", "new")
                        if side_specific and retained_mgr is not None and manager_launcher_supports_user_rollback(retained_mgr):
                            cmd = format_launcher_command(retained_mgr, "footprint migrate --restore-user-marketplace")
                            retry_hint = f"run {cmd} to retry pending user-settings restoration"
                        else:
                            retry_hint = (
                                "upgrade worktree-manager to a version supporting --restore-user-marketplace "
                                "and run 'worktree-manager footprint migrate --restore-user-marketplace' to restore pending user-global settings"
                            )
                    elif side == "new":
                        from .footprint_migration_footprints import format_user_marketplace_deferral_note

                        defer_note = format_user_marketplace_deferral_note(overlay_report.get("user_global_marketplace"))
                        if defer_note is not None:
                            notes.append(defer_note)
                            retry_hint = None
                        else:
                            retry_hint = "run 'agent-worktrees refresh-promoted-overlays --include-user-settings' to inspect"
                    else:
                        retry_hint = "run 'agent-worktrees refresh-promoted-overlays' to inspect"
                    if retry_hint is not None:
                        notes.append(
                            f"promoted-footprint overlay refresh finished with status "
                            f"{overlay_report.get('status')!r}; {retry_hint}"
                        )
            except OwnedCleanupError as error:
                setattr(error, "partial", result)
                self._lifecycle_cleanup = error
                context.uncertain = "lifecycle-cleanup-unconfirmed"
                raise
            except Exception as error:  # noqa: BLE001 - overlay refresh is best-effort post-switch
                result["promotedOverlays"] = {"status": "error", "error": _failure(error), "side": side}
                notes.append(f"promoted-footprint overlay refresh skipped: {_failure(error)}")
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
        return [{"reason": "launcher-not-restored", "name": name} for name in services.differences(home, record)]
