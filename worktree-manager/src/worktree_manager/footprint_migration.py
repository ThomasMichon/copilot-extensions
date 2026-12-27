"""Manager-owned ``footprint migrate``: move durable state between install footprints.

``--plan`` is read-only. ``--apply`` moves a legacy-footprint profile to the app
footprint and ``--rollback`` returns it, each under one combined maintenance
record: the install-contract marker and token, plus the standby notice that
other sessions read. Every step is journaled; legacy files are never modified
by apply, so legacy stays authoritative until the selector switches.

Apply sequence: plan, enter maintenance, stage, quiesce, drain, copy, switch,
verify, release. The real steps live in ``footprint_migration_receivers``;
what a profile cannot perform refuses up front, before maintenance is entered.
``--detach`` reruns the same migration as a durable detached process, since
quiesce and the drain end processes the invoking session depends on;
``--status`` reads its progress and receipt.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import application_footprints as footprints
from . import footprint_follow as follow
from . import footprint_migration_cli as _cli
from . import footprint_migration_copy as copying
from . import footprint_migration_detach as detaching
from . import footprint_migration_forwarding as forwarding
from . import footprint_migration_processes as processes
from . import footprint_migration_services as services
from . import footprint_migration_shims as shims
from . import footprint_migration_state as states
from . import footprint_reconciliation_custody as reconciliation

FORWARD = "legacy-to-new"
BACKWARD = "new-to-legacy"
_REFUSED, _STOPPED, _FAILED = 2, 3, 1
_FOREIGN_SHOWN = 20
# Drain-and-rebuild rounds before a still-changing state map stops the migration.
_SETTLE_ROUNDS = 3
# The write fence outlives the drain by the copy window; it also ends with this process.
_FENCE_MARGIN_SECONDS = 1800.0
# The copy, and then a background heartbeat from just before the selector may move
# until the migration ends, renew the fence at most this often.
_FENCE_RENEW_SECONDS = 30.0


@dataclass
class Context:
    """What one migration knows; step hooks read it and may add details."""

    home: Path
    direction: str
    state: states.StateMap
    owner_session: str | None = None
    drain_timeout: float = 120.0
    enumerator: processes.Enumerator = processes.enumerate_processes
    drain_interval: float = 0.5
    migration_id: str = ""
    holders: tuple[processes.ProcessInfo, ...] = ()
    manager_daemons: tuple[processes.ProcessInfo, ...] = ()
    steps: list[dict[str, Any]] = field(default_factory=list)
    quiesced: bool = False
    # Services an earlier kept failure left down that this migration's switch starts;
    # a failed keep owes them a start just like the services quiesce stopped.
    restart: list[str] = field(default_factory=list)
    # Persisted per-service global options (e.g. vault --configuration-root) for restart.
    restart_options: dict[str, list[str]] = field(default_factory=dict)
    # Set once the selector may point at the incoming footprint; cleared only after
    # a completed compensating switch. While set, the outgoing side is never resumed.
    switch_committed: bool = False
    # Receives one line per step event; the detached runner appends them to its log.
    progress: Callable[[str], None] | None = None
    # The first failure of ``progress``; the sink is then dropped, never a lifecycle action.
    progress_error: str | None = None
    # Set when the selected footprint cannot be read back: services stay stopped and
    # maintenance stays held until the operator recovers to ``recover_to``.
    uncertain: str | None = None
    recover_to: str | None = None
    # Set before the legacy resolvers may have been forwarded to the incoming runtime;
    # an apply that ends before its switch puts the originals back.
    forwarded: bool = False
    # Keeps the fence up from just before the selector may move until the migration ends.
    heartbeat: follow.FenceHeartbeat | None = None
    # Held maintenance: its token admits this migration's own lifecycle verbs.
    maintenance: Maintenance | None = field(default=None, repr=False)
    legacy_shims: bool | None = None  # Forward-switch legacy shims (None = default/env).
    hosted_cache: services.HostedSessionCache = field(default_factory=services.HostedSessionCache, repr=False)

    @property
    def suite(self) -> Path:
        return states.suite_root(self.home)

    def emit(self, message: str) -> None:
        if self.progress is None:
            return
        try:
            self.progress(message)
        except Exception as error:  # noqa: BLE001 - a log sink must never block recovery
            self.progress = None
            self.progress_error = f"{type(error).__name__}: {error}"

    def record(self, name: str, result: Any) -> None:
        self.steps.append({"step": name, "result": result})
        self.emit(f"{name}: done")

    def census_roots(self, *, incoming: bool = False) -> list[Path]:
        """The outgoing (or, with ``incoming``, the incoming) footprint's state roots."""
        legacy = (self.direction == FORWARD) != incoming
        roots = self.state.legacy_roots() if legacy else self.state.new_roots()
        # The suite root also holds this migration's journal and maintenance record;
        # its legacy project state is written only by agent-worktrees processes.
        suite = os.path.normcase(str(self.suite))
        return [root for root in roots if os.path.normcase(str(root)) != suite]

    def census_options(
        self, *, incoming: bool = False, include_leases: bool = True,
    ) -> dict[str, Any]:
        roots = self.census_roots(incoming=incoming)
        return {
            "protected": [self.home / f".{app}" for app in states.SSH_CARRIERS],
            "session_hosts": [root / "psmux" for root in roots],
            "manager_daemon_roots": [
                self.home / ".worktree-manager", self.suite / "apps" / "worktree-manager",
            ],
            "enumerator": self.enumerator,
            "writers": services.state_writers(roots),
            "hosted": self.hosted_cache.matcher(self.home, (*self.state.legacy_roots(), *self.state.new_roots(), self.suite)),
            "waiting": self.fence_waiters,
            "leased": self.writer_leases if include_leases else None,
        }

    def writer_leases(self) -> set[tuple[int, str]]:
        # Only a migration holding the maintenance record prunes; a plan reads.
        return follow.writer_leases(self.home, prune=bool(self.migration_id))

    def fence_waiters(self) -> dict[int, str]:
        """Writers registered at this migration's fence, or (for a plan) the raised one's."""
        current = self.migration_id
        if not current and follow.fence_active(self.home):
            try:
                current = (follow.read_fence(self.home) or {}).get("migrationId", "")
            except OSError:  # unreadable: no waiter can be attributed to it
                current = ""
        return follow.waiters(self.home, current) if current else {}


class Steps(Protocol):
    """The steps that act on services, launchers and installations."""

    def preflight(self, context: Context) -> list[dict[str, Any]]:
        """Refusals for steps this profile cannot perform; must not change anything."""

    def stage(self, context: Context) -> dict[str, Any]:
        """Step 3: stage every app into ``apps/`` (forward only)."""

    def quiesce(self, context: Context) -> dict[str, Any]:
        """Step 4: stop the outgoing footprint's services, except the SSH carriers."""

    def switch(self, context: Context) -> dict[str, Any]:
        """Step 7, after the selector is written: setup, launchers, Manager retirement."""

    def unswitch(self, context: Context) -> dict[str, Any]:
        """Undo a partial or failed switch while the incoming side is still selected.

        Stops the incoming services and restores the outgoing launchers; raise if
        the outgoing footprint cannot be made whole.
        """

    def restored(self, context: Context) -> dict[str, Any]:
        """After ``unswitch``, once the selector names the outgoing side again: hand
        the Manager daemon back, under the selection its retirement guard checks."""

    def keep(self, context: Context) -> dict[str, Any]:
        """Run the incoming services when a failed switch leaves the incoming side selected."""

    def resume(self, context: Context) -> dict[str, Any]:
        """Restart what quiesce stopped when the migration ends before the switch commits."""

    def verify(self, context: Context) -> list[dict[str, Any]]:
        """Step 8: footprint-specific verification problems."""


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    copying.write_json_private(path, value)


def selector_path(home: Path) -> Path:
    return footprints._selector_path(home)


def read_selector(home: Path) -> str:
    """The selector exactly as the installers read it, so both agree on every value."""
    return footprints.install_footprint(home)


def write_selector(home: Path, value: str) -> None:
    copying.write_private(selector_path(home), f"{value}\n".encode("ascii"))


def _installation_context() -> Any:
    # The canonical facade assembles its API from fragments at import time.
    from . import _installation_context as facade

    return facade


class Maintenance:
    """The combined record: install-contract token plus the conduct standby notice."""

    def __init__(self, home: Path, owner_session: str, summary: str) -> None:
        self.home = home
        self.owner_session = owner_session
        self.summary = summary
        self.token: str | None = None
        self.started_at: str | None = None
        self.sidecar = states.suite_root(home) / "maintenance.json"
        self.marker = states.suite_root(home) / "maintenance"

    def enter(self, expected_seconds: int) -> None:
        """Enter maintenance; ``token`` is set as soon as it is held, even if enrichment fails."""
        result = _installation_context().enter_maintenance(
            scope="user", owner=f"worktree-manager footprint migrate:{self.owner_session}",
            reason=self.summary, expected_duration_seconds=expected_seconds,
            os_profile=self.home,
        )
        self.token = result["token"]
        self.sidecar = Path(result["sidecar"])
        self.marker = Path(result.get("marker") or self.marker)
        record = json.loads(self.sidecar.read_text(encoding="utf-8"))
        self.started_at = record["enteredAt"]
        record.update(
            status="active", ownerSessionId=self.owner_session, summary=self.summary,
            startedAt=self.started_at,
        )
        _atomic_json(self.sidecar, record)

    def release(self) -> dict[str, Any]:
        """Release, then publish the completion notice only where no new owner has entered."""
        token, self.token = self.token, None
        if token is None:
            return {"released": False, "reason": "not-entered"}
        result = _installation_context().release_maintenance(
            scope="user", maintenance_token=token, os_profile=self.home,
        )
        report: dict[str, Any] = {"released": bool(result.get("released"))}
        if not report["released"]:
            # The record is not ours to replace: someone else holds or cleared it.
            return {**report, "reason": result.get("reason"), "notice": "skipped-not-released"}
        notice = copying.json_bytes({
            "version": 1, "status": "complete", "ownerSessionId": self.owner_session,
            "startedAt": self.started_at, "summary": self.summary,
        })
        # Release removed both files; a marker or sidecar now belongs to a new owner,
        # and an exclusive create never replaces its active notice.
        if os.path.lexists(self.marker) or not copying.create_private_exclusive(
            self.sidecar, notice,
        ):
            return {**report, "notice": "skipped-new-owner"}
        return {**report, "notice": "published", "sidecar": str(self.sidecar)}

    def hold(self, reason: str, recovery: str) -> dict[str, Any]:
        """Keep maintenance entered for the operator, naming the recovery in its notice."""
        report: dict[str, Any] = {
            "released": False, "held": reason, "marker": str(self.marker),
            "sidecar": str(self.sidecar),
        }
        try:
            record = json.loads(self.sidecar.read_text(encoding="utf-8"))
            record.update(status="active", summary=f"{self.summary}: {reason}. {recovery}")
            _atomic_json(self.sidecar, record)
        except Exception as error:  # noqa: BLE001 - the marker alone still holds maintenance
            report["noticeError"] = f"{type(error).__name__}: {error}"
        return report


def _process_record(process: processes.ProcessInfo) -> dict[str, Any]:
    return {"pid": process.pid, "exe": process.exe, "cmdline": process.cmdline}


def _expected_selector(direction: str) -> str:
    """The footprint a migration in ``direction`` starts from."""
    return "legacy" if direction == FORWARD else "new"


def _assess(context: Context, steps: Steps) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read-only assessment shared by plan, apply and rollback."""
    home = context.home
    refusals = [dict(refusal, step="plan") for refusal in context.state.refusals]
    selector = read_selector(home)
    expected = _expected_selector(context.direction)
    if selector != expected:
        refusals.append({
            "step": "plan", "reason": f"selector-not-{expected}", "selector": selector,
        })
    applied: dict[str, Any] | None = None
    journals: list[dict[str, Any]] = []
    state_summary: dict[str, Any] = {}
    try:
        journals = states.read_journals(home)
        applied = states.latest_applied(home)
        state_summary = states.summary(context.state)
        foreign = (
            states.foreign_state(home, context.state) if context.direction == FORWARD else []
        )
    except (OSError, ValueError) as error:
        # An unreadable tree is never treated as empty: that would miss state to move.
        refusals.append({"step": "plan", "reason": "state-scan-failed",
                         "detail": f"{type(error).__name__}: {error}"})
    else:
        if foreign:
            refusals.append({
                "step": "plan", "reason": "target-has-foreign-state", "count": len(foreign),
                "paths": foreign[:_FOREIGN_SHOWN],
            })
        if context.direction == BACKWARD:
            refusals.extend(reconciliation.rollback_refusals(applied))
    write_fence = follow.describe_fence(home)
    if write_fence["state"] in {"unreadable", "invalid"}:
        refusals.append({"step": "drain", "reason": f"fence-{write_fence['state']}"})
    if os.path.lexists(states.suite_root(home) / "maintenance"):
        refusals.append({"step": "maintenance", "reason": "maintenance-active"})
    try:
        found = processes.census(context.census_roots(), **context.census_options())
    except follow.WriterLeaseScanError as error:
        found = None
        refusals.append({"step": "drain", "reason": "writer-lease-scan-failed", "detail": str(error)})
    if found is not None:
        context.holders = found.holders
        context.manager_daemons = tuple(
            process for reason, process in found.excluded if reason == "manager-daemon"
        )
    if found is not None and found.hosting:
        refusals.append({
            "step": "drain", "reason": "hosted-by-state-writer",
            "detail": "an ancestor of this process writes migrated state and cannot exit "
            "while migrate runs; run migrate with --detach, or outside it (for example "
            "not under 'agent-worktrees run')",
            "processes": [_process_record(process) for process in found.hosting],
        })
    incoming_found = processes.census(
        context.census_roots(incoming=True),
        **context.census_options(incoming=True, include_leases=False),
    )
    incoming_blockers, incoming_refusal = services.incoming_writer_blockers(incoming_found.holders, home=home, migrated_roots=(*context.state.legacy_roots(), *context.state.new_roots(), context.suite), cache=context.hosted_cache)
    if incoming_refusal is not None:
        refusals.append(incoming_refusal)
    report = {
        "direction": context.direction, "home": str(home), "selector": selector, "writeFence": write_fence,
        "staged": states.staged_apps(home), "stateMap": state_summary,
        "processes": found.report() if found is not None else None,
        "receivers": [services.classify(process, home=home, migrated_roots=(*context.state.legacy_roots(), *context.state.new_roots(), context.suite), cache=context.hosted_cache) for process in context.holders],
        **({"incomingReceivers": incoming_blockers} if incoming_blockers else {}),
        "journals": [
            {key: journal.get(key) for key in ("migrationId", "direction", "state", "createdAt")}
            for journal in journals
        ],
        "revertible": applied["migrationId"] if applied else None,
        "forwarding": forwarding.report(home),
    }
    describe = getattr(steps, "describe", None)
    if callable(describe):
        report.update(describe(context))
    recorded = None if context.direction == FORWARD or applied is None else applied["migrationId"]
    refusals += forwarding.front_door_refusals(home, recorded) + steps.preflight(context)
    return report, refusals


def _context(home: Path, direction: str, **options: Any) -> Context:
    return Context(home=home, direction=direction, state=states.build_map(home), **options)


def plan(home: Path, steps: Steps, **options: Any) -> dict[str, Any]:
    """Strictly read-only: the state map, selector, running processes and refusals."""
    direction = FORWARD if read_selector(home) == "legacy" else BACKWARD
    context = _context(home, direction, **options)
    report, refusals = _assess(context, steps)
    return {"action": "footprint-migrate", "mode": "plan", **report,
            "refusals": refusals, "ready": not refusals}


def _run(context: Context, name: str, action: Callable[[], Any]) -> Any:
    context.emit(f"{name}: started")
    try:
        result = action()
    except Exception as error:
        partial = getattr(error, "partial", None)
        if isinstance(partial, dict):
            # The step kept going past failures: keep what it did do.
            context.steps.append({"step": name, "result": partial,
                                  "error": f"{type(error).__name__}: {error}"})
        context.emit(f"{name}: failed: {type(error).__name__}: {error}")
        raise
    context.record(name, result)
    return result


def _migrate(context: Context, steps: Steps, body: Callable[[Maintenance], dict[str, Any]],
             mode: str) -> dict[str, Any]:
    report, refusals = _assess(context, steps)
    owner = context.owner_session or os.environ.get("COPILOT_AGENT_SESSION_ID", "")
    if not owner.strip():
        refusals.append({"step": "maintenance", "reason": "owner-session-required"})
    base = {"action": "footprint-migrate", "mode": mode, **report}
    if refusals:
        return {**base, "outcome": "refused", "refusals": refusals}
    context.owner_session = owner
    context.migration_id = (
        states.utc_now().replace(":", "").replace("-", "") + "-" + secrets.token_hex(4)
    )
    summary = f"footprint migrate {context.direction} ({context.migration_id})"
    maintenance = context.maintenance = Maintenance(context.home, owner, summary)
    result: dict[str, Any] = {"outcome": "failed"}
    try:
        try:
            maintenance.enter(int(context.drain_timeout) + 7200)
        except ValueError as error:
            if maintenance.token is not None:
                raise
            # Nothing was entered: another owner holds maintenance.
            refusals.append({"step": "maintenance", "reason": "maintenance-enter-failed",
                             "detail": str(error)})
            return {**base, "outcome": "refused", "refusals": refusals}
        selector = read_selector(context.home)
        if selector != _expected_selector(context.direction):
            # Another migration finished between assessment and maintenance.
            refusals.append({"step": "maintenance", "reason": "selector-changed",
                             "selector": selector})
            result = {"outcome": "refused", "refusals": refusals}
        else:
            result = body(maintenance)
    except Exception as error:  # noqa: BLE001 - reported with the failing step
        result = {"outcome": "failed", "error": f"{type(error).__name__}: {error}"}
    finally:
        if context.heartbeat is not None:
            renewal = context.heartbeat.stop()
            if renewal:
                result["fenceRenewalErrors"] = renewal
        if context.uncertain is not None:
            # The fence ends with this process; this hold outlives it until repair.
            try:
                follow.hold_recovery(context.home, context.migration_id)
            except OSError as error:
                result["recoveryHoldError"] = f"{type(error).__name__}: {error}"
        try:
            follow.lower_fence(context.home, context.migration_id)
        except OSError as error:  # its owner exits soon, which also ends it
            result["fenceError"] = f"{type(error).__name__}: {error}"
        os.environ.pop(follow.FENCE_OWNER_ENV, None)
        if context.uncertain is None and not context.switch_committed:
            # Nothing was switched. The legacy footprint keeps its own resolvers; a
            # stopped rollback keeps forwarding and gives the app footprint its doors back.
            if context.direction == FORWARD and context.forwarded:
                folder = states.migration_dir(context.home, context.migration_id)
                forwarding.report_unforward(result, [folder])
            elif context.direction == BACKWARD:
                forwarding.report_restored_doors(result, context.home, context.migration_id)
        if context.quiesced and result.get("outcome") not in ("applied", "rolled-back"):
            if context.uncertain is not None:
                result["resumeSkipped"] = context.uncertain
            elif context.switch_committed:
                result["resumeSkipped"] = "switch-committed"
            else:
                try:
                    _run(context, "resume", lambda: steps.resume(context))
                except Exception as error:  # noqa: BLE001 - reported; release still follows
                    result["resumeError"] = f"{type(error).__name__}: {error}"
        if context.uncertain is not None:
            recovery = _uncertain_recovery(context, maintenance)
            result.update(uncertain=context.uncertain, recovery=recovery,
                          maintenance=maintenance.hold(context.uncertain, recovery))
        elif maintenance.token is not None:
            try:
                result["maintenance"] = maintenance.release()
            except Exception as error:  # noqa: BLE001 - the marker stays; never fake a notice
                result["maintenance"] = {"released": False, "error": str(error)}
                result["outcome"] = "failed"
            else:
                services.finish_deferred_restore(context, steps, result, _run, maintenance=maintenance)
        if context.progress_error is not None:
            result["progressError"] = context.progress_error
    return {**base, "migrationId": context.migration_id, "ownerSessionId": owner,
            "startedAt": maintenance.started_at, "steps": context.steps, **result}


def _staged_version(staged: Any) -> str | None:
    """The agent-worktrees version the stage step put into ``apps/``, if it says."""
    apps = staged.get("apps") if isinstance(staged, dict) else None
    for app in apps if isinstance(apps, list) else ():
        if isinstance(app, dict) and app.get("app") == forwarding.APP:
            version = app.get("version")
            return version if isinstance(version, str) else None
    return None


def _forward(context: Context, version: str | None) -> None:
    """Point the outgoing resolvers that live sessions call at the follow-aware ones.

    Runs before the fence: an outgoing resolver that predates follow-the-move would
    neither wait for the copy nor follow the switch.
    """
    folder = states.migration_dir(context.home, context.migration_id)
    context.forwarded = True
    _run(context, "forward", lambda: forwarding.forward(context.home, folder, version))


def _fence(context: Context) -> None:
    """Hold live hook and CLI writers from before the copy until the selector settles."""
    seconds = _fence_window(context)
    # Lifecycle verbs this process runs go through the same resolvers: never fence them.
    os.environ[follow.FENCE_OWNER_ENV] = context.migration_id
    follow.raise_fence(context.home, context.migration_id, seconds)
    context.emit("fence: raised")


def _fence_window(context: Context) -> float:
    return context.drain_timeout * _SETTLE_ROUNDS + _FENCE_MARGIN_SECONDS


def _renew_fence(context: Context) -> None:
    """Keep the fence up, or stop: once it lapsed, fenced writers may have resumed."""
    try:
        held = follow.renew_fence(context.home, context.migration_id, _fence_window(context))
    except OSError as error:
        raise RuntimeError(f"write fence could not be renewed: {error}") from error
    if not held:
        raise RuntimeError("write fence lapsed before the selector settled; nothing was switched")


def _fence_ticker(context: Context) -> Callable[[], None]:
    return follow.renewal_ticker(lambda: _renew_fence(context), _FENCE_RENEW_SECONDS)


def _hold_or_fail(context: Context, journal: dict[str, Any]) -> None:
    """Renew the fence before the selector moves; a lapsed one fails the copy."""
    try:
        _renew_fence(context)
    except RuntimeError:
        journal.update(state="failed", problems=[{"reason": "fence-lapsed"}])
        states.write_journal(context.home, journal)
        raise


def _drain(context: Context) -> processes.Census:
    return processes.drain(
        context.census_roots(), timeout=context.drain_timeout,
        interval=context.drain_interval, **context.census_options(),
    )


def _settle(context: Context) -> dict[str, Any] | None:
    """Drain writers, then rebuild the state map from what they left behind.

    A project registered during quiesce or the drain adds roots the plan's map
    lacked. The map is rebuilt after the drain, and any new roots are drained
    too, so a copied registry never points at project state that was not copied.
    Returns a stop result, or ``None`` once the map is stable and writers are gone.
    """
    for _round in range(_SETTLE_ROUNDS):
        context.emit("drain: started")
        try:
            found = _drain(context)
        except follow.WriterLeaseScanError as error:
            return {"outcome": "stopped-before-copy", "reason": "writer-lease-scan-failed",
                    "detail": str(error)}
        context.record("drain", found.report())
        if found.holders:
            return {
                "outcome": "stopped-before-copy", "reason": "writers-still-running",
                "holders": [_process_record(process) for process in found.holders],
            }
        rebuilt = states.build_map(context.home)
        if rebuilt.refusals:
            return {"outcome": "stopped-before-copy", "reason": "state-map-refused",
                    "refusals": rebuilt.refusals}
        stable = rebuilt.root_keys() == context.state.root_keys()
        context.state = rebuilt
        if stable:
            return None
    return {"outcome": "stopped-before-copy", "reason": "state-map-unstable"}


def _quiesced(context: Context) -> list[str]:
    """The services owed a start: those quiesce reported stopping, and those the
    switch adopted from an earlier kept failure."""
    return sorted({
        app for step in context.steps
        if step.get("step") == "quiesce" and isinstance(step.get("result"), dict)
        for app in step["result"].get("stopped", ()) if isinstance(app, str)
    } | set(context.restart))


def _observed_selector(home: Path) -> tuple[str | None, str | None]:
    """The selector as read now, or ``None`` and why it could not be read."""
    try:
        return read_selector(home), None
    except (OSError, ValueError) as error:
        return None, f"{type(error).__name__}: {error}"


def _uncertain_recovery(context: Context, maintenance: Maintenance) -> str:
    """The operator's steps once the selected footprint could not be read back."""
    if context.uncertain == "lifecycle-cleanup-unconfirmed":
        return "Verify and settle the outstanding lifecycle command before releasing maintenance or retrying migration."
    starts = []
    for app in _quiesced(context):
        try:
            starts.append(f"'{app} {' '.join(services.service(app).start)}'")
        except Exception:  # noqa: BLE001 - name it even without its start verb
            starts.append(f"'{app}'")
    side = context.recover_to or "legacy"
    if context.uncertain == "legacy-shims-uncertain":
        return shims.uncertain_recovery_message(
            side=context.recover_to or read_selector(context.home),
            selector_file=selector_path(context.home),
            marker=maintenance.marker, sidecar=maintenance.sidecar,
            recovery_file=follow.recovery_path(context.home), starts=starts,
        )
    return (
        f"the footprint selector {selector_path(context.home)} could not be read after it "
        f"was reverted to '{side}', whose launchers are installed; services stay stopped "
        f"and maintenance and state writers stay held. To recover: write '{side}' to that "
        f"file, remove {maintenance.marker}, {maintenance.sidecar} and "
        f"{follow.recovery_path(context.home)}, run 'worktree-manager mux-daemon "
        "ensure', then start "
        + (", ".join(starts) if starts else "nothing: no service was stopped")
    )


def _publish(context: Context) -> None:
    """Tell live processes what moved, before the selector says so.

    Readers take the direction from the selector, so a published record never
    names the wrong side; the fence stays up until the migration ends.
    """
    follow.write_selected(
        context.home, migration_id=context.migration_id, direction=context.direction,
        selector="new" if context.direction == FORWARD else "legacy",
        roots=[root.report() for root in context.state.roots],
    )


def _record_restarts(context: Context, journal: dict[str, Any], owed: list[str]) -> None:
    journal["restart"] = owed
    opts = {app: list(v) for app, v in context.restart_options.items() if app in owed and v}
    if opts:
        journal["restartOptions"] = opts


def _keep(context: Context, steps: Steps, journal: dict[str, Any]) -> None:
    """Keep the incoming side selected; repair shims first, then start services."""
    record = follow.read_selected(context.home)
    if record is None or record.get("migrationId") != context.migration_id:
        try:
            _publish(context)
        except Exception as error:  # noqa: BLE001 - live sessions then keep their pins
            journal["followError"] = f"{type(error).__name__}: {error}"
    if context.direction == FORWARD and shims.shims_enabled(context.legacy_shims):
        owed = _quiesced(context)
        held = shims.reinstate_on_failure(
            context.home, selector=read_selector(context.home), journal=journal,
            field="shimRestoreError", prefix="", restart=owed,
        )
        if held is not None:
            _record_restarts(context, journal, owed)
            context.uncertain, context.recover_to = held
            return
    try:
        _run(context, "keep", lambda: steps.keep(context))
    except Exception as error:  # noqa: BLE001 - the original failure is what propagates
        journal["keepError"] = f"{type(error).__name__}: {error}"
        _record_restarts(context, journal, _quiesced(context))


def _switch_and_verify(
    context: Context, steps: Steps, journal: dict[str, Any], selector: str, previous: str,
) -> dict[str, Any]:
    home = context.home
    # A copy or a verify that outlived the fence may have let fenced writers resume.
    _hold_or_fail(context, journal)
    # Check the copy before anything starts: once services run they change their state.
    changed = [{"reason": "target-changed", "path": path} for path in states.verify(journal)]
    if changed:
        journal.update(state="failed", problems=changed)
        states.write_journal(home, journal)
        raise RuntimeError(f"copy verification failed: {json.dumps(changed)}")
    incoming = context.direction == FORWARD
    before = states.fingerprint(context.state, new_side=incoming)
    _hold_or_fail(context, journal)
    # Activation, verification and compensation can outlast any fixed window: from
    # here until the migration ends the fence is renewed in the background.
    context.heartbeat = follow.FenceHeartbeat(
        home, context.migration_id, _fence_window(context), _FENCE_RENEW_SECONDS,
    ).start()
    # Published before the selector commits, so every selector readers can observe
    # (even after an interruption here) already has its record.
    _publish(context)
    context.switch_committed = True
    try:
        write_selector(home, selector)
        _run(context, "switch", lambda: steps.switch(context))
        if incoming:
            _run(context, "legacy-shims", lambda: shims.install(home, enabled=context.legacy_shims))
        journal["state"] = "switched"
        states.write_journal(home, journal)
        problems: list[dict[str, Any]] = []
        if read_selector(home) != selector:
            problems.append({"reason": "selector-not-written", "expected": selector})
        problems += _run(context, "verify", lambda: steps.verify(context))
        if incoming:
            problems += forwarding.problems(home)
        if problems:
            raise RuntimeError(f"verification failed: {json.dumps(problems)}")
    except Exception as error:
        if context.uncertain == "lifecycle-cleanup-unconfirmed":
            journal.update(state="switched", uncertainty=context.uncertain, error=str(error))
            _record_restarts(context, journal, _quiesced(context))
            states.write_journal(home, journal)
            raise
        try:
            _run(context, "unswitch", lambda: steps.unswitch(context))
        except Exception as compensation:
            if context.uncertain == "lifecycle-cleanup-unconfirmed":
                journal.update(state="switched", uncertainty=context.uncertain, compensationError=str(compensation))
                _record_restarts(context, journal, _quiesced(context))
                states.write_journal(home, journal)
                raise
            # The incoming footprint may still be live: keep the selector and stay switched.
            journal.update(state="switched", error=f"{type(error).__name__}: {error}",
                           compensationError=f"{type(compensation).__name__}: {compensation}")
            _keep(context, steps, journal)
            states.write_journal(home, journal)
            raise
        try:
            written = states.changed_paths(
                before, states.fingerprint(context.state, new_side=incoming),
            )
        except Exception as scan:
            # Without the comparison the switch cannot be undone safely: unswitch put
            # the outgoing launchers back, so restore the incoming ones and stay switched.
            journal.update(state="switched", error=f"{type(error).__name__}: {error}",
                           fingerprintError=f"{type(scan).__name__}: {scan}")
            _keep(context, steps, journal)
            states.write_journal(home, journal)
            raise RuntimeError(
                "could not compare the incoming state after the failed switch; the "
                f"incoming footprint stays selected: {type(scan).__name__}: {scan}"
            ) from error
        if written:
            # Incoming services already wrote state the outgoing side lacks: reselecting
            # the outgoing footprint would strand those writes, so the switch stands.
            journal.update(state="switched", error=f"{type(error).__name__}: {error}",
                           incomingWrites=written[:50])
            _keep(context, steps, journal)
            states.write_journal(home, journal)
            raise RuntimeError(
                "incoming services wrote state during the failed switch; the incoming "
                f"footprint stays selected: {len(written)} files"
            ) from error
        # The copy left the outgoing side intact, so it stays authoritative.
        try:
            write_selector(home, previous)
        except Exception as revert:
            journal["selectorError"] = f"{type(revert).__name__}: {revert}"
            # The write can fail after its rename lands: act on what is now selected.
            observed, unreadable = _observed_selector(home)
            if observed == selector:
                # unswitch already restored the outgoing launchers: put the incoming
                # ones back.
                journal.update(state="switched", error=f"{type(error).__name__}: {error}")
                _keep(context, steps, journal)
                states.write_journal(home, journal)
                raise
            if observed != previous:
                context.uncertain, context.recover_to = "selector-uncertain", previous
                journal.update(state="selector-uncertain",
                               error=f"{type(error).__name__}: {error}",
                               restart=_quiesced(context))
                journal["selectorReadError" if unreadable else "selectorObserved"] = (
                    unreadable or observed
                )
                states.write_journal(home, journal)
                raise RuntimeError(
                    "the footprint selector could not be read back after it was reverted; "
                    "services stay stopped and maintenance stays held"
                ) from revert
            journal["selectorObserved"] = observed
        context.switch_committed = False
        if incoming:
            states.restore_receipt_for(home, journal, journal)
            try:
                _run(context, "legacy-shims-remove", lambda: shims.remove(home))
            except Exception as shim_error:
                context.uncertain, context.recover_to = "legacy-shims-uncertain", previous
                journal.update(state="legacy-shims-uncertain", error=f"{type(error).__name__}: {error}",
                               shimRemoveError=f"{type(shim_error).__name__}: {shim_error}", restart=_quiesced(context))
                states.write_journal(home, journal)
                raise RuntimeError("legacy forwarding shims could not be restored after switch rollback; "
                                   "services stay stopped and maintenance stays held") from shim_error
        try:
            _run(context, "handoff", lambda: steps.restored(context))
        except Exception as handoff:  # noqa: BLE001 - the outgoing services still resume
            journal["handoffError"] = f"{type(handoff).__name__}: {handoff}"
            if not isinstance(getattr(handoff, "partial", None), dict):
                context.steps.append({"step": "handoff", "error": journal["handoffError"]})
        journal.update(state="failed", error=f"{type(error).__name__}: {error}")
        states.write_journal(home, journal)
        raise
    return journal


def apply(home: Path, steps: Steps, **options: Any) -> dict[str, Any]:
    """Legacy to app footprint: stage, quiesce, drain, copy, switch, verify."""
    context = _context(home, FORWARD, **options)

    def body(_maintenance: Maintenance) -> dict[str, Any]:
        staged = _run(context, "stage", lambda: steps.stage(context))
        context.quiesced = True
        _run(context, "quiesce", lambda: steps.quiesce(context))
        _forward(context, _staged_version(staged))
        _fence(context)
        stopped = _settle(context)
        if stopped is not None:
            return stopped
        tick = _fence_ticker(context)
        journal = states.new_journal(home, FORWARD, context.migration_id)
        journal["reconciliationCustody"] = reconciliation.capture(
            context.steps, forwarding_enabled=shims.shims_enabled(context.legacy_shims),
            session_hosts=[root / "psmux" for root in context.census_roots()],
        )
        context.emit("copy: started")
        states.copy_forward(home, context.state, journal, tick)
        context.record("copy", {"files": len(journal["entries"])})
        _switch_and_verify(context, steps, journal, "new", "legacy")
        journal["state"] = "applied"
        states.write_journal(home, journal)
        return _receipt(context, journal, "applied")

    return _migrate(context, steps, body, "apply")


def rollback(home: Path, steps: Steps, **options: Any) -> dict[str, Any]:
    """App footprint back to legacy, keeping work done on the new side."""
    context = _context(home, BACKWARD, **options)

    def body(_maintenance: Maintenance) -> dict[str, Any]:
        applied = states.latest_applied(home)
        if applied is None:
            raise RuntimeError("no applied migration to roll back")
        if "pendingReconciliation" in applied:
            raise RuntimeError("settle the reconciliation receipt before rollback")
        context.quiesced = True
        _run(context, "quiesce", lambda: steps.quiesce(context))
        # A legacy resolver an installer rewrote since the apply would write the
        # legacy side during the copy back instead of waiting at the fence; the app
        # footprint's front doors never wait, so the recorded legacy ones go back first.
        _forward(context, None)
        _run(context, "front-doors", lambda: forwarding.publish_front_doors(
            home, context.migration_id, str(applied["migrationId"])))
        _fence(context)
        stopped = _settle(context)
        if stopped is not None:
            return stopped
        tick = _fence_ticker(context)
        journal = states.new_journal(home, BACKWARD, context.migration_id)
        context.emit("copy: started")
        states.copy_back(home, context.state, applied, journal, tick)
        context.record("copy", {
            "files": len(journal["entries"]), "unchanged": journal["unchanged"],
            "deletedOnNew": journal["deletedOnNew"], "narrowed": len(journal["narrowed"]),
        })
        def _reinstate(field: str, prefix: str = "") -> None:
            held = shims.reinstate_on_failure(
                home, selector=read_selector(home), journal=journal,
                field=field, prefix=prefix, restart=_quiesced(context),
            )
            if held is not None:
                context.uncertain, context.recover_to = held
                states.write_journal(home, journal)

        try:
            _run(context, "legacy-shims-remove", lambda: shims.remove(
                home, forwarding_folder=states.migration_dir(home, context.migration_id),
            ))
        except Exception:
            _reinstate("error", "legacy-shims-uncertain: ")
            raise
        try:
            _switch_and_verify(context, steps, journal, "legacy", "new")
        except Exception:
            _reinstate("shimRestoreError")
            raise
        states.restore_receipt_for(home, applied, journal)
        journal["state"] = "rolled-back"
        states.write_journal(home, journal)
        receipt = _receipt(context, journal, "rolled-back")
        # The legacy footprint is selected again: give it back its own resolvers.
        forwarding.report_unforward(receipt, [
            states.migration_dir(home, context.migration_id),
            states.migration_dir(home, str(applied["migrationId"])),
        ])
        return receipt

    return _migrate(context, steps, body, "rollback")


def _receipt(context: Context, journal: dict[str, Any], outcome: str) -> dict[str, Any]:
    receipt = {
        "schema": "copilot-extensions.footprint-migration-receipt", "version": 1,
        "migrationId": context.migration_id, "direction": context.direction,
        "outcome": outcome, "completedAt": states.utc_now(),
        "files": len(journal["entries"]), "selector": read_selector(context.home),
    }
    path = states.journal_root(context.home) / context.migration_id / "receipt.json"
    _atomic_json(path, receipt)
    return {"outcome": outcome, "journal": str(path.with_name("journal.json")),
            "receipt": str(path)}


def _exit_code(result: dict[str, Any]) -> int:
    outcome = result.get("outcome")
    if result.get("mode") in ("plan", "status") or outcome in (
        "applied", "rolled-back", "detached", "launch-settled",
    ):
        return 0
    return {"refused": _REFUSED, "stopped-before-copy": _STOPPED}.get(str(outcome), _FAILED)


_parser = _cli.parser
_runner_arguments = _cli.runner_arguments


def _detach(home: Path, args: argparse.Namespace, steps: Steps,
            options: dict[str, Any]) -> dict[str, Any]:
    """Assess here, then hand the migration to a detached runner."""
    direction = FORWARD if args.apply else BACKWARD
    context = _context(home, direction, **options)
    report, refusals = _assess(context, steps)
    # The runner is not this process's descendant, so this session's hosting no longer blocks.
    refusals = [refusal for refusal in refusals if refusal.get("reason") != "hosted-by-state-writer"]
    owner = (context.owner_session or os.environ.get("COPILOT_AGENT_SESSION_ID", "")).strip()
    if not owner:
        refusals.append({"step": "maintenance", "reason": "owner-session-required"})
    try:
        arguments = _runner_arguments(args, owner)
    except ValueError as error:
        refusals.append({"step": "detach", "reason": "source-unresolvable", "detail": str(error)})
        arguments = []
    return detaching.launch(
        home, mode="apply" if args.apply else "rollback",
        arguments=arguments, refusals=refusals, report=report,
    )


def main(argv: list[str] | None = None) -> int:
    from .footprint_migration_receivers import RealFootprints, ReceiverSteps

    args = _cli.parse_arguments(argv)
    if args.command == "reconcile":
        return _cli.reconciliation(args)
    if args.command == "leases":
        from .footprint_lease_cleanup import main as leases

        return leases(args)
    home = Path.home()
    if args.status or args.settle_launch:
        result = detaching.status(home) if args.status else detaching.settle(home)
        print(json.dumps(result, indent=2))
        return _exit_code(result)
    footprint = None if args.footprint is None else args.footprint.absolute()
    steps = ReceiverSteps(footprint=footprint, footprints=RealFootprints(args.source, args.ref))
    options: dict[str, Any] = {}
    try:
        if args.plan:
            result = plan(home, steps, **options)
        else:
            options.update(owner_session=args.owner_session, drain_timeout=args.drain_timeout)
            if args.no_legacy_shims:
                options["legacy_shims"] = False
            migrate = apply if args.apply else rollback
            if args.detach:
                result = _detach(home, args, steps, options)
            elif args.runner_of is not None:
                result = detaching.runner_entry(
                    home, args.runner_of,
                    lambda progress: migrate(home, steps, progress=progress, **options),
                    run_id=args.run_id,
                )
            else:
                result = migrate(home, steps, **options)
    except (OSError, ValueError) as error:
        result = {"action": "footprint-migrate", "outcome": "failed", "error": str(error)}
    print(json.dumps(result, indent=2))
    return _exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
