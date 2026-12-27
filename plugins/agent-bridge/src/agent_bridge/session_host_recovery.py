"""Session Host authority recovery and reattach helpers."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar, cast

from repository_policy import AgentHostingError

from .connect import ConnectTracker
from .session_status import SessionStatus
from .session_host.codespace_transport import codespace_session_operation
from .session_host_launch_fence import is_retiring
from .session_manager import (
    _append_plugin_dirs,
    _container_remote_child_argv,
    Session,
    RemoteHostRecoveryPendingError,
    log,
)

if TYPE_CHECKING:
    from .acp_client import AcpClient
    from .session_manager import SessionManager


def _core() -> Any:
    from . import session_manager as core

    return core


_Operation = TypeVar("_Operation", bound=Callable[..., Any])


def _codespace_operation(function: _Operation) -> _Operation:
    """Apply the CodeSpace serialization decorator, keeping the signature."""
    decorate: Callable[[_Operation], _Operation] = codespace_session_operation
    return decorate(function)


def _authority_v2(record: Any) -> bool:
    """Whether a remote record is far-side authoritative (never pruned on a
    failed attach)."""
    extra = getattr(record, "extra", None)
    return isinstance(extra, dict) and bool(extra.get("remote_authority_v2"))


class _SessionHostRecoveryMixin:
    """Session Host authority recovery and reattach helpers."""

    def unreattached_restart_sessions(self) -> list[str]:
        """Return previously active/recoverable sessions still stopped after restart."""
        from .daemon_skew import unreattached_legacy_restart_sessions

        self = cast("SessionManager", self)
        return unreattached_legacy_restart_sessions(
            self._sessions, getattr(self, "_reattached_session_ids", set()),
        )

    def _claim_host_record(self, rec: Any, *, exact: bool = False) -> bool:
        """Claim ``rec`` for this process's own generation (Phase 3).

        Returns True when this generation now owns the claim (either it
        already did, or it just recovered a stale one -- no live handshake
        needed) and False when a live *different* generation still holds it,
        in which case the caller must not reattach. A missing/no-op host
        index or generation id (should not happen outside a stripped-down
        test double) is treated as "claim not required" -- True -- so this
        never blocks a caller that predates Phase 3's claim wiring.
        """
        self = cast("SessionManager", self)
        if self._host_index is None or not getattr(self, "_generation_id", None):
            return not exact
        from .session_host.host_index import ClaimConflict
        from .session_host.host_inventory import HostInventoryError
        from agent_remote_driver.session_host.osutil import pid_alive

        try:
            self._host_index.claim(
                rec.session_id,
                generation=self._generation_id,
                owner_pid=os.getpid(),
                pid_alive=pid_alive,
                **({"expected": rec} if exact else {}),
            )
        except ClaimConflict as exc:
            log.info(
                "Not reattaching %s: still claimed by a live generation "
                "(pid=%s) -- will retry once it releases",
                rec.session_id, exc.held_by_pid,
            )
            return False
        except KeyError:
            # ``rec.session_id`` isn't tracked in this process's own
            # ``HostIndex`` -- in real operation every record reaching this
            # point came from ``self._host_index.all()`` in the first place,
            # so this is unreachable there; it only happens with a
            # lightweight test double that supplies records without
            # registering them. Treat it as "claim not applicable" (permit
            # the reattach) rather than blocking, since the safety net this
            # method exists for -- a durably tracked claim -- simply isn't in
            # play for an untracked record.
            return not exact
        except HostInventoryError:
            if exact:
                return False
            raise
        return True

    async def reattach_session_hosts(
        self,
        *,
        remote_recovery_timeout: float = 60.0,
        claim_hosts: bool = True,
        recover_cold: bool = True,
    ) -> int:
        """Reconnect to every surviving Session Host on startup (goal 3).

        After an agent-bridge restart, ``_rehydrate`` has marked host-backed
        sessions STOPPED. This reads the durable host index and, for each host
        whose process is still alive, re-establishes the ACP connection over the
        reattached loopback endpoint and **adopts** the existing ACP session --
        no child respawn, no lost session. Dead hosts are pruned. Returns the
        count reattached. No-op when no host index exists.

        ``claim_hosts=False`` (PR #4543 review) skips the generation-claim
        step entirely -- used for a **passive** cutover instance's own
        startup scan. A record with no recorded owner is, correctly,
        "recoverable" by design (Phase 2's claim/release/recover contract),
        but on this repo's first rollout of Phase 3 -- and for any record a
        generation registered without ever claiming its own writes -- that
        would let a still-passive, not-yet-promoted daemon claim (and
        reattach to) a Session Host the truly active old generation is still
        live and driving, before the verified-retirement gate ever runs. A
        passive instance therefore still warms up its ACP connections (the
        pre-Phase-3, goal-3 behavior, unchanged) but does not touch claim
        state; the post-cutover retry (``/api/v1/session-hosts/reattach``,
        called only once the old generation is *confirmed* exited) is the
        sole place claiming happens for a promoted generation. A normal
        (non-passive) cold start still claims at startup as before -- there
        is no other live generation to race in that case.

        **Version-mux (Phase 4).** A host advertising a wire-envelope protocol
        this frontend no longer speaks (a rare breaking host-layer change) is
        *not* driven with incompatible client code. Per :func:`plan_host`:
        a compatible host is reattached; an incompatible host whose child is
        still alive is **left running** so it keeps its child until the child's
        own stop (goal 1 -- never reap mid-turn); an incompatible host whose
        child has already stopped is reaped so it stops pinning its old install.
        """
        self = cast("SessionManager", self)
        if self._host_index is None:
            return 0
        self._rehydrate(merge=True)
        # Reload from the latest on-disk state before scanning (PR #4543
        # review): this process's own in-memory snapshot can predate a
        # concurrent writer's registration -- most importantly the other
        # daemon generation during a cutover -- and a per-record `claim()`
        # reload cannot discover a session id absent from the stale scan
        # below in the first place.
        self._host_index.refresh()
        if claim_hosts:
            # Before the first await: retiring venues are reserved again.
            self._reserve_retiring_targets()
        from .privileged_plugins import PrivilegedLaunchRefused
        from .session_host.version_mux import HostDisposition, plan_host
        from .session_host_launch_fence import LaunchFencePendingError

        loop = asyncio.get_running_loop()
        startup_budget = max(0.0, float(remote_recovery_timeout))
        deadline = loop.time() + startup_budget
        startup_session_ids = {
            session.session_id
            for session in self._sessions.values()
            if session.status not in {SessionStatus.ENDED, SessionStatus.FAILED}
            and session.background_recovery_enabled
        }
        recovery_budget = min(
            startup_budget / 2,
            max(0.0, deadline - loop.time()),
        )
        recovered = await self._recover_remote_host_records(
            session_ids=startup_session_ids,
            timeout_seconds=recovery_budget,
        )
        if recovered:
            log.info(
                "Recovered %d remote Session Host record(s) from far-side "
                "authority files",
                recovered,
            )
        self._prune_dead_hosts()
        await self._finish_interrupted_retirements()
        from .session_host.startup_index import abandoned_first_hosted_start

        reattached = 0
        now = time.time()
        for rec in self._live_host_records():
            from .cold_outages import latest

            # Recovery/earlier attachments await; the predecessor can persist
            # another session or its ACP identity while this scan is in flight.
            self._rehydrate(merge=True, session_id=rec.session_id)
            stored = self._db.get_session(rec.session_id)
            if stored is not None and stored.get("runtime_custody_json") is not None:
                log.info("Skipping unenrolled acquisition Host reattach for %s", rec.session_id)
                continue
            if latest(self._db, rec.session_id) is not None:
                # Cold-series attachment and launch share the durable/kernel
                # recovery owner, including registered replacement hosts.
                continue
            session = self._sessions.get(rec.session_id)
            if session is not None and session.client is not None and session.client.is_running:
                continue
            if (
                session is not None
                and session.status in {SessionStatus.ENDED, SessionStatus.FAILED}
            ):
                if (
                    claim_hosts
                    and abandoned_first_hosted_start(rec, session.status.value, session.acp_session_id)
                    and self._claim_host_record(rec, exact=True)
                ):
                    await self._reap_unless_busy(
                        rec, "failed hosted startup has no ACP identity", require_exit=False,
                    )
                log.info(
                    "Skipping startup reattach for terminal session %s (%s)",
                    rec.session_id, session.status.value,
                )
                continue
            if session is not None and not session.background_recovery_enabled:
                log.info("Skipping startup reattach for dormant session %s", rec.session_id)
                continue
            if (
                rec.session_id in self._remote_recovery_skipped
                or rec.session_id in self._remote_recovery_inconclusive
            ):
                log.info(
                    "Skipping startup reattach for %s because its remote venue "
                    "could not be authoritatively inspected",
                    rec.session_id,
                )
                continue
            if deadline - loop.time() <= 0:
                self._hold_inspected(rec, discard_skipped=False, allow_absent=True)
                log.warning(
                    "Startup Session Host reattach budget exhausted before %s",
                    rec.session_id,
                )
                continue
            plan = plan_host(
                protocol_version=rec.protocol_version,
                child_alive=self._rec_child_alive(rec),
                age_seconds=(now - rec.created_at) if rec.created_at else None,
                stale_reap_seconds=self._session_host_stale_reap_seconds,
            )
            if plan.disposition is HostDisposition.STRAND:
                log.info(
                    "Session %s pinned to incompatible Session Host "
                    "(proto=%s, build=%s, pid=%s); %s",
                    rec.session_id, rec.protocol_version, rec.host_version,
                    rec.host_pid, plan.reason,
                )
                continue
            if plan.disposition in (HostDisposition.REAP_STOPPED,
                                    HostDisposition.FORCE_REAP):
                # REAP_STOPPED rests on a child-liveness reading, so a hosted
                # launch needs exit evidence; FORCE_REAP is the age policy.
                await self._reap_unless_busy(
                    rec, plan.reason,
                    require_exit=plan.disposition is not HostDisposition.FORCE_REAP,
                )
                continue
            if claim_hosts and not self._claim_host_record(rec):
                # A live different generation still owns this record -- do not
                # reattach out from under it (the effort's own "the next
                # generation earns the handoff, never assumes it" behavior).
                # Deliberately NOT added to `_remote_recovery_inconclusive`
                # (PR #4543 review): that set is checked at the *top* of this
                # very loop on every later call, so recording a claim
                # conflict there would permanently block every future
                # reattach attempt for this session -- including the
                # post-cutover retry this mechanism exists to make succeed
                # once the other generation actually releases it. A claim
                # conflict is retried on the next scan for free; it is not a
                # terminal "could not authoritatively inspect" outcome the
                # way remote-recovery inconclusiveness is.
                continue
            session = self._sessions.get(rec.session_id)
            if session is None or not session.acp_session_id:
                if session is not None and self._session_metadata_in_use(session):
                    log.info(
                        "Deferring orphan decision for %s: session metadata is in use",
                        rec.session_id,
                    )
                    continue
                # A live host with no adoptable session -- ended out from under
                # it (its row was deleted) or a pre-#1786 orphan. Reap it rather
                # than leak the host + child forever.
                # Orphan policy (no session to own it), not a liveness reading.
                await self._reap_unless_busy(
                    rec, "no adoptable session on reattach", require_exit=False,
                )
                continue

            remaining = deadline - loop.time()
            if remaining <= 0:
                self._hold_inspected(rec, discard_skipped=False, allow_absent=True)
                log.warning(
                    "Startup Session Host reattach budget exhausted before %s",
                    rec.session_id,
                )
                continue
            # A request-driven resume_session() already holds this session's
            # `_lifecycle_lock` for the exact same reattach-or-respawn decision.
            # Racing it from this background startup pass would let both paths
            # read/recover the far-side authority and establish competing
            # forwards concurrently. Skip here (non-blocking check-then-acquire
            # is safe -- no `await` happens between them) and leave the session
            # for resume_session (or a later reconciliation pass) to finish.
            if session._lifecycle_lock.locked():
                self._hold_inspected(rec, discard_skipped=False, allow_absent=True)
                log.info(
                    "Skipping startup reattach for %s: an in-flight "
                    "resume/lifecycle operation already owns it",
                    rec.session_id,
                )
                continue
            try:
                from .placement_admission import PlacementAdmissionError, resume_placement_guard

                class _ReattachNotAttached(Exception):
                    pass

                async with session._lifecycle_lock:
                    guard = (
                        resume_placement_guard(self, session)
                        if claim_hosts
                        else contextlib.nullcontext()
                    )
                    try:
                        with guard:
                            attached = await asyncio.wait_for(
                                self._reattach_one(
                                    rec, session, new_status=SessionStatus.IDLE,
                                    send_resume=(
                                        getattr(rec, "resume_on_reattach", False)
                                        or session.restart_status
                                        == SessionStatus.STARTING.value
                                    ),
                                    # A failed remote attach may be a transient SSH/control-plane
                                    # outage while the far-side host, child, and auth relay are
                                    # still serving tools. Retain its record and relay ownership;
                                    # only an authoritative far-side liveness probe may declare it
                                    # dead. Local PIDs remain directly authoritative.
                                    prune_on_fail=(
                                        getattr(rec, "boundary", "local") == "local"
                                        or not _authority_v2(rec)
                                    ),
                                ),
                                timeout=remaining,
                            )
                            if not attached:
                                raise _ReattachNotAttached()
                    except _ReattachNotAttached:
                        attached = False
            except PlacementAdmissionError as exc:
                log.warning(
                    "Startup Session Host reattachment refused for %s (placement occupied: %s)",
                    rec.session_id, exc,
                )
                continue
            except PrivilegedLaunchRefused:
                log.warning(
                    "Privileged Session Host reattachment refused for %s; retaining its host",
                    rec.session_id,
                )
                continue
            except LaunchFencePendingError as exc:
                self._hold_inspected(rec, discard_skipped=False, allow_absent=True)
                log.warning("Startup Session Host reattach for %s pending: %s", rec.session_id, exc)
                continue
            except asyncio.TimeoutError:
                self._hold_inspected(rec, discard_skipped=False, allow_absent=True)
                log.warning(
                    "Startup Session Host reattach timed out for %s after %.1fs",
                    rec.session_id, remaining,
                )
                continue
            if attached:
                reattached_ids: set[str] = getattr(self, "_reattached_session_ids", set())
                reattached_ids.add(session.session_id)
                self._reattached_session_ids = reattached_ids
                reattached += 1
        if reattached:
            log.info("Reattached %d session(s) to surviving Session Hosts", reattached)
        if claim_hosts:
            from .owned_passes import PASS_BUDGET_S
            from .pending_stop import retry_pending_stops

            # Owed stops reach their launches within what is left of the startup budget.
            await retry_pending_stops(
                self, budget=min(PASS_BUDGET_S, max(0.0, deadline - loop.time())),
            )
        if claim_hosts and recover_cold:
            from .cold_outages import recover

            reattached += await recover(self)
        if claim_hosts:
            from . import queued_recovery

            queued_recovery.restore(self)  # owed recoveries the restart dropped
        return reattached

    async def _recover_remote_host_records(
        self,
        *,
        allow_wake: bool = False,
        session_ids: set[str] | None = None,
        timeout_seconds: float = 120.0,
    ) -> int:
        """Rebuild missing remote HostIndex rows from far-side records.

        The frontend DB identifies adoptable ACP sessions and their remote venue
        targets. The Session Host itself is authoritative for host/child PID,
        port, nonce, version, and relay-forward metadata.
        """
        self = cast("SessionManager", self)
        if self._host_index is None:
            return 0
        from .relay_state import get_live_relay_port
        from .session_host.codespace_transport import (
            build_codespace_spawner,
            parse_codespace_target,
        )
        from .session_host.container_transport import build_container_spawner
        from .session_host.spawner import RemoteHostDeadError
        from .session_host_recovery_outcomes import (
            apply_remote_recovery_outcome,
            reserve_retiring_target,
        )
        from .session_launch_lock import launch_lock_epoch

        groups: dict[str, tuple[Any, list[tuple[Session, Any]]]] = {}
        # Read with ``existing``, before any await: an outcome applies only if
        # no other operation has held the session's launch lock since.
        epochs: dict[str, int | None] = {}
        for session in self._sessions.values():
            if session_ids is not None and session.session_id not in session_ids:
                continue
            target = session.target
            has_container_target = (
                isinstance(target.container, dict)
                and bool(target.container.get("name"))
            )
            if not session.acp_session_id and not has_container_target:
                continue
            existing = self._host_index.get(session.session_id)
            if existing is not None and (not _authority_v2(existing) or is_retiring(existing)):
                # A retiring launch is never rebuilt from far-side authority,
                # but keeps its venue reserved until its stop is confirmed.
                reserve_retiring_target(self, existing)
                continue
            cs_target = None
            container_target = (
                target.container
                if isinstance(target.container, dict)
                and target.container.get("name")
                else None
            )
            if isinstance(target.codespace, dict) and target.codespace.get("name"):
                cs_target = target.codespace
            elif target.spawn_command:
                cs_target = parse_codespace_target(target.spawn_command)
            if not cs_target and not container_target:
                continue
            if container_target:
                name = f"container:{container_target['name']}"
                if name not in groups:
                    spawner = build_container_spawner(
                        container_target,
                        ready_timeout=self._timeouts.session_host_ready,
                        unexpected_reap_seconds=(
                            self._session_host_unexpected_reap_seconds
                        ),
                        active_reap_seconds=(
                            self._session_host_active_reap_seconds
                        ),
                    )
                    groups[name] = (spawner, [])
            elif cs_target:
                codespace_name = cs_target["name"]
                name = f"codespace:{codespace_name}"
                if name not in groups:
                    spawner = build_codespace_spawner(
                        codespace_name,
                        cs_target.get("repo") or "",
                        ready_timeout=self._timeouts.session_host_ready,
                        relay_port=get_live_relay_port(),
                        unexpected_reap_seconds=(
                            self._session_host_unexpected_reap_seconds
                        ),
                        active_reap_seconds=(
                            self._session_host_active_reap_seconds
                        ),
                    )
                    groups[name] = (spawner, [])
            groups[name][1].append((session, existing))
            epochs[session.session_id] = launch_lock_epoch(session)

        semaphore = asyncio.Semaphore(3)

        async def _inspect_group(
            spawner: Any, entries: list[tuple[Session, Any]]
        ) -> list[tuple[Session, Any, str, Any]]:
            async with semaphore:
                inspect_before_connect = (
                    not allow_wake
                    or getattr(spawner, "boundary", "") == "container"
                )
                if inspect_before_connect:
                    try:
                        can_inspect = await spawner.can_inspect_without_wake()
                    except Exception:
                        log.warning(
                            "Could not determine remote venue state without waking; "
                            "skipping startup authority inspection",
                            exc_info=True,
                        )
                        return [
                            (session, existing, "unknown", None)
                            for session, existing in entries
                        ]
                    if not can_inspect:
                        status = (
                            "dead"
                            if getattr(spawner, "boundary", "") == "container"
                            else "skipped"
                        )
                        return [
                            (session, existing, status, None)
                            for session, existing in entries
                        ]
                results: list[tuple[Session, Any, str, Any]] = []
                for session, existing in entries:
                    try:
                        record = await spawner.recover_record(session.session_id)
                        status = "live" if record is not None else "missing"
                        results.append((session, existing, status, record))
                    except RemoteHostDeadError:
                        results.append((session, existing, "dead", None))
                    except Exception:
                        log.warning(
                            "Could not inspect remote Session Host authority for %s",
                            session.session_id,
                            exc_info=True,
                        )
                        results.append((session, existing, "unknown", None))
                return results

        task_entries = {
            asyncio.create_task(_inspect_group(spawner, entries)): entries
            for spawner, entries in groups.values()
        }
        tasks = list(task_entries)
        if not tasks:
            return 0
        done, pending = await asyncio.wait(tasks, timeout=timeout_seconds)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if pending:
            log.warning(
                "Remote Session Host authority recovery timed out with %d "
                "remote venue group(s) still pending after %.1fs",
                len(pending), timeout_seconds,
            )
            for task in pending:
                for session, existing in task_entries[task]:
                    self._hold_inspected(existing, session.session_id, discard_skipped=False)

        recovered = 0
        for task in done:
            try:
                results = task.result()
            except Exception:
                log.warning(
                    "Remote Session Host authority recovery group failed",
                    exc_info=True,
                )
                for session, existing in task_entries[task]:
                    self._hold_if_current(
                        session.session_id, existing,
                        functools.partial(self._remote_recovery_skipped.add, session.session_id),
                    )
                continue
            for session, existing, status, record in results:
                try:
                    recovered += await apply_remote_recovery_outcome(
                        self, session, existing, status, record,
                        epoch=epochs[session.session_id],
                    )
                except Exception as exc:
                    log.warning("Could not apply remote Session Host recovery for %s (%s); "
                                "holding it", session.session_id, type(exc).__name__)
                    self._hold_inspected(existing, session.session_id)
        return recovered

    async def _try_reattach_live_host(
        self, session: Session, *, permission_callback: Any | None = None,
    ) -> bool:
        """Adopt a still-alive Session Host for ``session`` instead of respawning.

        For a host-backed session whose frontend transport dropped (laptop sleep,
        tunnel flap, SSH sever) but whose Session Host + copilot child survive on
        the far side, reattach and adopt the running child -- recovering the
        in-flight/just-finished turn -- rather than spawning a *fresh* child +
        ``load_session``, which abandons the running work (the #145 "each send
        does a fresh load_session, losing the mid-turn tool call" symptom).

        Returns True on a successful reattach. No-op (False) unless Session-Host
        mode is on and a live, protocol-compatible host record exists for this
        session. Passes ``send_resume=False``: a caller resuming to submit a new
        prompt drives the turn itself, and it avoids re-entering ``submit_prompt``
        from within a resume.
        """
        self = cast("SessionManager", self)
        from .acquisition_launch_owner import require_unassociated_session

        require_unassociated_session(self, session, operation="Host reattachment")
        if self._host_index is None:
            return False
        # ``resume_session`` has already admitted this row strictly and
        # finished any interrupted retirement (``_admit_relaunch``), so these
        # early returns cannot bypass the launch fence.
        if not session.acp_session_id:
            return False
        rec = self._host_index.get(session.session_id)
        authority_v2 = (
            rec is not None
            and getattr(rec, "boundary", "local") != "local"
            and _authority_v2(rec)
        )
        if rec is None or authority_v2:
            await self._recover_remote_host_records(
                allow_wake=True,
                session_ids={session.session_id},
            )
            rec = self._host_index.get(session.session_id)
            if session.session_id in self._remote_recovery_inconclusive:
                raise RemoteHostRecoveryPendingError(
                    f"Remote Session Host state is inconclusive for "
                    f"{session.session_id}; refusing to spawn a duplicate "
                    "Copilot process"
                )
            if rec is None:
                return False
        if is_retiring(rec):
            # A committed reap decision is finished, never reattached or
            # respawned over: the old launch (a remote one's far side too)
            # must be proven gone first, and an unfinished retirement raises
            # pending to the resume.
            await self._finish_retirement(rec, "finishing an interrupted retirement before resume")
            return False
        container_target = (
            session.target.container
            if isinstance(session.target.container, dict)
            else {}
        )
        if (
            container_target.get("launch_pending_session_id")
            == session.session_id
        ):
            if rec is not None:
                await self._reap_launch(
                    rec,
                    "partially launched container Session Host",
                )
            raise RemoteHostRecoveryPendingError(
                f"Container Session Host cleanup is pending for "
                f"{session.session_id}; refusing to attach or spawn a "
                "duplicate Copilot process"
            )
        if not self._rec_host_alive(rec) or not self._rec_child_alive(rec):
            from .hosted_transport_launch import hosted_reap_authorized, is_hosted_transport

            if not is_hosted_transport(rec):
                return False
            # A failed liveness query is not an exit: a hosted launch is
            # retired only on positive exit evidence, and never respawned
            # alongside an unknown one.
            if not await asyncio.to_thread(hosted_reap_authorized, rec):
                raise RemoteHostRecoveryPendingError(
                    f"Hosted Session Host for {session.session_id} is not confirmed "
                    "gone; refusing to spawn a duplicate Copilot process"
                )
            await self._reap_launch(rec, "hosted Session Host exited before resume")
            return False
        from .session_host.version_mux import HostDisposition, plan_host

        plan = plan_host(
            protocol_version=rec.protocol_version,
            child_alive=True,
            age_seconds=(time.time() - rec.created_at) if rec.created_at else None,
            stale_reap_seconds=self._session_host_stale_reap_seconds,
        )
        authority_v2 = _authority_v2(rec)
        if plan.disposition is not HostDisposition.REATTACH:
            if (
                getattr(rec, "boundary", "local") != "local"
                and authority_v2
            ):
                raise RemoteHostRecoveryPendingError(
                    f"Remote Session Host for {session.session_id} is still "
                    f"authoritative but cannot be reattached: {plan.reason}"
                )
            return False
        relay_required = (
            getattr(rec, "boundary", "local") == "container"
            and container_target.get("relay_remote_port") is not None
        )
        attached = await self._reattach_one(
            rec,
            session,
            new_status=SessionStatus.IDLE,
            send_resume=False,
            refresh_relays=relay_required,
            require_relay_ready=relay_required,
            permission_callback=permission_callback,
        )
        if (
            not attached
            and getattr(rec, "boundary", "local") != "local"
            and authority_v2
        ):
            raise RemoteHostRecoveryPendingError(
                f"Could not reattach remote Session Host for "
                f"{session.session_id}; retained its authority record and "
                "credential relay, refusing to spawn a duplicate Copilot process"
            )
        return attached

    @_codespace_operation
    async def _resume_via_new_remote_host(
        self,
        session: Session,
        *,
        on_acp_event: Any,
        permission_callback: Any | None,
        load_existing: bool = True,
        resume_preferences: dict[str, str] | None = None,
    ) -> tuple[AcpClient, str] | None:
        """Replace a dead remote Host and load/create its ACP session."""
        self = cast("SessionManager", self)
        target = session.target
        container_target = (
            target.container
            if isinstance(target.container, dict)
            and target.container.get("name")
            else None
        )
        if container_target is not None:
            from .venue_plugins import resolve_controller_cwd
            controller_cwd = await resolve_controller_cwd(
                target, caller_session_id=getattr(session, "caller_session_id", None),
                affinity_id=getattr(session, "caller_id", None),
            )
            from .relay_state import get_live_relay_port
            from .session_host.container_transport import (
                build_container_spawner,
                cleanup_container_session_host,
                ensure_container_ready,
                prepare_container_session_host,
            )
            from .session_host.spawner import RemoteSpawnCleanupPendingError

            already_held = (
                session.session_id in self._container_lock_sessions
            )
            self._acquire_container_lock(
                session.session_id, container_target["name"],
            )
            prepared = None
            try:
                await ensure_container_ready(container_target)
                prepared = await prepare_container_session_host(
                    container_target,
                    get_live_relay_port(),
                )
                container_target["ssh"] = prepared["ssh"]
                container_target["state_command"] = prepared["state_command"]
                self._db.update_session_target(
                    session.session_id,
                    target.to_json(),
                    target.cwd,
                )
                spawner = build_container_spawner(
                    container_target,
                    prepared=prepared,
                    ready_timeout=self._timeouts.session_host_ready,
                    unexpected_reap_seconds=(
                        self._session_host_unexpected_reap_seconds
                    ),
                    active_reap_seconds=self._session_host_active_reap_seconds,
                    require_relay_ready=True,
                )
                remote_cwd = (
                    prepared.get("workspace_folder")
                    or container_target.get("workspace_folder")
                    or None
                )
                if target.subdir:
                    from .subtree_targeting import resolve_remote_subdir
                    remote_cwd = resolve_remote_subdir(remote_cwd, target.subdir)
                core = _core()
                from .venue_plugins import prepare_venue_plugins
                async def prepare_container_child(argv: list[str]) -> list[str]:
                    plugin_dirs = await prepare_venue_plugins(
                        container_target, spawner.transport, cast(str, remote_cwd),
                        remote_env=prepared.get("remote_env"), controller_cwd=controller_cwd,
                        plugin_policy=target.plugin_policy,
                    )
                    return _container_remote_child_argv(
                        container_target, prepared, plugin_dirs, copilot_args=target.copilot_args,
                        remote_cwd=remote_cwd if target.subdir else None,
                    )
                spawner.prepare_child = prepare_container_child
                tracker = ConnectTracker(
                    session.event_log.append if session.event_log is not None else None,
                    session_id=session.session_id,
                )
                return await self._connect_via_session_host(
                    target,
                    tracker=tracker,
                    session_id=session.session_id,
                    on_acp_event=on_acp_event,
                    permission_callback=permission_callback,
                    mcp_servers=session.mcp_servers,
                    spawner=spawner,
                    remote_child_argv=_container_remote_child_argv(
                        container_target,
                        prepared,
                        [],
                        copilot_args=target.copilot_args,
                        remote_cwd=remote_cwd if target.subdir else None,
                    ),
                    remote_cwd=remote_cwd,
                    load_session_id=(session.acp_session_id if load_existing else None),
                    model=session.model_override, effort=session.effort_override,
                    resume_preferences=resume_preferences,
                )
            except Exception as exc:
                if isinstance(exc, RemoteSpawnCleanupPendingError):
                    self._set_container_launch_pending(
                        session.session_id,
                        True,
                    )
                elif not already_held:
                    self._release_container_lock(session.session_id)
                raise
            finally:
                if prepared is not None:
                    with contextlib.suppress(Exception):
                        await cleanup_container_session_host(
                            container_target,
                            prepared,
                        )
        cs_target = (
            target.codespace
            if isinstance(target.codespace, dict)
            and target.codespace.get("name")
            else None
        )
        if cs_target is None and target.spawn_command:
            from .session_host.codespace_transport import parse_codespace_target

            cs_target = parse_codespace_target(target.spawn_command)
        if not cs_target:
            return None
        cs_target = dict(cs_target)
        from .venue_plugins import resolve_controller_cwd
        controller_cwd = await resolve_controller_cwd(
            target, caller_session_id=getattr(session, "caller_session_id", None),
            affinity_id=getattr(session, "caller_id", None),
        )
        from .relay_state import get_live_relay_port
        from .session_host.codespace_transport import build_codespace_spawner, codespace_provider_call
        from .session_host.spawner import RemoteSpawnCleanupPendingError

        # Same-machine mirror of the container lock reclaim above
        # (claim-consistency sweep): a resumed codespace Session Host must
        # also re-acquire its CodeSpace's same-machine TargetLock.
        already_held = session.session_id in self._codespace_lock_sessions
        self._acquire_codespace_lock(session.session_id, cs_target["name"])
        try:
            core = _core()
            async with codespace_provider_call(
                core._resolve_relay_launch_env, cs_target["name"], get_live_relay_port(),
            ) as (relay_prelude, relay_port):
                pass
            spawner = build_codespace_spawner(
                cs_target["name"],
                cs_target.get("repo") or "",
                ready_timeout=self._timeouts.session_host_ready,
                relay_port=relay_port,
                provision_prelude=relay_prelude,
                unexpected_reap_seconds=self._session_host_unexpected_reap_seconds,
                active_reap_seconds=self._session_host_active_reap_seconds,
            )
            from .session_host.codespace_transport import resolve_execution_workspace
            from .subtree_targeting import apply_codespace_subtree
            base_ws = await resolve_execution_workspace(cs_target, spawner.transport)
            remote_cwd, acp_command = apply_codespace_subtree(
                cs_target, base_ws, subdir=target.subdir, plugin_policy=target.plugin_policy,
            )
            if target.cwd and base_ws != target.cwd:
                raise AgentHostingError("CodeSpace recovery changed the retained execution checkout")
            target.codespace = cs_target
            target.cwd = base_ws
            self._db.update_session_target(session.session_id, target.to_json(), base_ws)
            from .venue_plugins import prepare_venue_plugins
            from .session_host.codespace_transport import codespace_child_preparer
            spawner.prepare_child = codespace_child_preparer(
                cs_target, spawner.transport, prelude=relay_prelude,
                controller_cwd=controller_cwd, prepare_plugins=prepare_venue_plugins,
                append_plugin_dirs=_append_plugin_dirs,
            )
            tracker = ConnectTracker(
                session.event_log.append if session.event_log is not None else None,
                session_id=session.session_id,
            )
            return await self._connect_via_session_host(
                target,
                tracker=tracker,
                session_id=session.session_id,
                on_acp_event=on_acp_event,
                permission_callback=permission_callback,
                mcp_servers=session.mcp_servers,
                spawner=spawner,
                remote_child_argv=["bash", "-lc", relay_prelude + acp_command],
                remote_cwd=remote_cwd,
                load_session_id=(session.acp_session_id if load_existing else None),
                model=session.model_override, effort=session.effort_override,
                resume_preferences=resume_preferences,
            )
        except BaseException as exc:
            if isinstance(exc, RemoteSpawnCleanupPendingError):
                self._set_container_launch_pending(session.session_id, True)
            elif not already_held:
                from .session_manager import _codespace_claim_key

                if _codespace_claim_key(session.target) is None:
                    self._release_codespace_lock(session.session_id)
            raise

    async def _codespace_host_available(
        self,
        rec: Any,
        session: Session,
        availability: dict[str, bool],
    ) -> bool:
        """Check venue availability without SSH, once per CodeSpace per pass."""
        self = cast("SessionManager", self)
        from .session_host.codespace_transport import (
            CodeSpaceTransport,
            parse_codespace_target,
        )

        name = (getattr(rec, "endpoint", None) or {}).get("codespace")
        if not name:
            target = session.target
            cs_target = target.codespace
            if not isinstance(cs_target, dict) or not cs_target.get("name"):
                cs_target = parse_codespace_target(target.spawn_command or [])
            name = (cs_target or {}).get("name")
        if not isinstance(name, str) or not name:
            self._remote_recovery_skipped.add(rec.session_id)
            log.warning(
                "Skipping background reattach for %s: CodeSpace identity "
                "is unavailable for a no-wake availability check",
                rec.session_id,
            )
            return False
        if name not in availability:
            try:
                availability[name] = await CodeSpaceTransport(name).is_running()
            except Exception:
                availability[name] = False
                log.warning(
                    "Could not check CodeSpace %s without waking; "
                    "skipping background reattach",
                    name, exc_info=True,
                )
        if not availability[name]:
            self._remote_recovery_skipped.add(rec.session_id)
            return False
        self._remote_recovery_skipped.discard(rec.session_id)
        return True
