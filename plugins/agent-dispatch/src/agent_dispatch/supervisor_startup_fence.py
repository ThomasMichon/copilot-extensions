"""Close terminal startup through the coordinator before cleanup or capacity reuse."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from .client import DispatchError
from .queue_records import SpawnState, Status
from .spawn_factories import _machine_from_owner, _parse_fleet_body_handle, _parse_local_body_handle

if TYPE_CHECKING:
    from collections.abc import Callable

    from .client import DispatchClient
    from .spawn_factories import FleetColdFn, FleetVerdictFn, LocalBodyVerdictFn, LocalColdFn

log = logging.getLogger("agent-dispatch.supervisor")

# Distinguishes a claim refused only by a delivered/current owner wake (which a
# proven-absent body may waive) from every other refusal.
_WAKE_EXCLUDED = object()
_WAKE_EXCLUSION_TEXT = "current owner wake excludes physical cooling"


class TerminalStartupMixin:
    if TYPE_CHECKING:
        client: DispatchClient
        fleet_verdict_fn: FleetVerdictFn
        fleet_cold_fn: FleetColdFn
        local_body_verdict_fn: LocalBodyVerdictFn
        local_cold_fn: LocalColdFn
        _cooled_reservations: set[str]
        _cold_retry_after: dict[str, float]
        _dormant_since: dict[str, float]
        _dormant_body: dict[str, tuple[Any, Any, Any]]
        dormant_grace_seconds: float
        _terminal_startup_blocks: set[str]
        _pool_reservations: Callable[..., list[dict[str, Any]]]
        _matches_pool: Callable[[dict[str, Any]], bool]

    def _retained_cli_machine(self, reservation: dict[str, Any], task: dict[str, Any]) -> str | None:
        """Resolve a retained native body's location, never the observer's host."""
        execution_machine = reservation.get("execution_machine")
        if execution_machine is not None:
            if isinstance(execution_machine, str) and execution_machine.strip():
                return execution_machine
            log.warning("retained CLI execution machine is invalid for reservation %s", reservation.get("key"))
            return None
        session = reservation.get("session_handle")
        if session and task.get("owner_session_id") == session:
            machine = _machine_from_owner(task.get("completed_by") or task.get("owner"))
            if machine:
                return machine
        try:
            attachments = self.client.attachments(task["id"])
        except (DispatchError, AttributeError):
            log.warning("retained CLI location unavailable for task %s", task.get("id"))
            return None
        machines = {
            item["machine"]
            for item in attachments
            if item.get("session_id") == session
            and item.get("worktree_id") == reservation.get("worktree")
            and isinstance(item.get("machine"), str) and item["machine"]
        }
        return next(iter(machines)) if len(machines) == 1 else None

    def _cool_dormant_bodies(self) -> int:
        """Stop suspended bodies while excluding every concurrent resume.

        A body is stopped only after it has stayed suspended for
        ``dormant_grace_seconds`` as observed by this supervisor; a restart
        restarts the grace window rather than guessing at earlier history.

        Preserve the cold session handle. An awaiting-steer task releases its
        exclusive resource after stop publication; resume must reacquire it.
        """
        from . import tracking
        from .supervisor import _ReservationsUnavailable

        cooled = attempted = 0
        now = time.time()
        try:
            spawned = self._pool_reservations(state=SpawnState.SPAWNED, strict=True)
        except _ReservationsUnavailable:
            # An unknown listing must not prune grace starts and restart windows.
            return 0
        live_keys = {str(res.get("key") or "") for res in spawned}
        spawned_keys_seen = {k for k in live_keys if k}
        owned_tokens: dict[str, str] = getattr(self, "_owned_cooling_tokens", {})
        self._owned_cooling_tokens = owned_tokens
        active_cooling: set[str] = getattr(self, "_active_cooling_keys", set())
        self._active_cooling_keys = active_cooling
        for stale in set(self._dormant_since) - live_keys:
            self._forget_dormant(stale)
        for res in spawned:
            if attempted >= 10:
                break
            key = str(res.get("key") or "")
            if not key:
                continue
            try:
                task = self.client.get(res["task_id"])
            except DispatchError:
                continue
            if not self._matches_pool(task) or task.get("status") != Status.SUSPENDED:
                self._forget_dormant(key)
                continue
            if now < self._cold_retry_after.get(key, 0.0):
                continue
            fleet = _parse_fleet_body_handle(res.get("session_handle"))
            local_sid = _parse_local_body_handle(res.get("session_handle"))
            if fleet is None and local_sid is None:
                continue
            if not self._dormant_grace_elapsed(key, res, task, now):
                continue
            gone_before = False
            cooling_token = self._claim_cooling(res, task, report_wake_exclusion=True)
            if cooling_token is _WAKE_EXCLUDED:
                # A body observed gone after the claim was refused has nothing
                # to stop, so a delivered owner wake cannot race a stop and
                # must not hold its lane forever. The probe is charged to the
                # sweep budget and an unproven verdict backs off like a failed
                # stop, so excluded reservations cannot monopolize the sweep.
                attempted += 1
                gone_before = self._dormant_body_gone(fleet, local_sid)
                cooling_token = (
                    self._claim_cooling(res, task, body_gone=True) if gone_before else None
                )
                if not isinstance(cooling_token, str):
                    self._cold_retry_after[key] = now + 60.0
                    continue
            elif isinstance(cooling_token, str):
                attempted += 1
            if not isinstance(cooling_token, str):
                continue
            stopped = False
            try:
                if gone_before:
                    # The guard was granted on the pre-claim GONE verdict and
                    # nothing is stopped, so publish cold directly: a second
                    # probe could only strand the guard without a stop.
                    stopped = True
                elif fleet is not None:
                    stopped = (
                        self.fleet_verdict_fn(*fleet) == tracking.GONE or self.fleet_cold_fn(*fleet)
                    )
                elif local_sid is not None:
                    stopped = (
                        self.local_body_verdict_fn(local_sid) == tracking.GONE
                        or self.local_cold_fn(local_sid)
                    )
            except Exception:
                log.exception("failed to cool dormant reservation %s", key)
            if not stopped:
                self._retain_terminal_startup(res, task, "cooling outcome unproven; guard retained")
                self._cold_retry_after[key] = now + 60.0
                continue
            # Waiter opt-in release is decided by record_cold() against the current waiter,
            # never this snapshot, which a newer waiter may already have superseded.
            release_exclusive = bool(task.get("awaiting_steer"))
            try:
                cold_res = self.client.record_cold(
                    key, release_exclusive=release_exclusive,
                    startup_revision=res.get("startup_revision"), cooling_token=cooling_token,
                )
            except DispatchError:
                log.exception("failed to publish cold reservation %s; guard retained", key)
                self._cold_retry_after[key] = now + 60.0
                continue
            self._cooled_reservations.add(key)
            self._cold_retry_after.pop(key, None)
            self._forget_dormant(key)
            cooled += 1
            log.info(
                "cooled dormant worker for task %s (%s)%s",
                task.get("id"), key,
                (" (released exclusive_key: awaiting_steer)" if release_exclusive
                 else " (released exclusive_key: run_waiter)"
                 if isinstance(cold_res, dict) and cold_res.get("exclusive_released") else ""),
            )
        # Re-stop any already-COLD suspended reservation whose bridge body is still live
        # (e.g., after an interrupted stop or host reboot skew), guarded by a coordinator
        # cooling claim (never adopting another supervisor's active cooling_token) and
        # strictly bounded on every task lookup with rotating probes + non-live backoff.
        try:
            cold_list = self._pool_reservations(state=SpawnState.COLD, strict=True)
        except _ReservationsUnavailable:
            cold_list = []
        cold_cursor = getattr(self, "_cold_probe_cursor", "")
        ordered_cold = sorted(cold_list, key=lambda item: str(item.get("key") or ""))
        rotated_cold = (
            [r for r in ordered_cold if str(r.get("key") or "") > cold_cursor]
            + [r for r in ordered_cold if str(r.get("key") or "") <= cold_cursor]
        )
        cold_probes = 0
        for res in rotated_cold:
            if attempted >= 10 or cold_probes >= 3:
                break
            key = str(res.get("key") or "")
            if not key or key in spawned_keys_seen or key in active_cooling:
                continue
            if now < self._cold_retry_after.get(key, 0.0):
                continue
            # Charge every task lookup against the bounded sweep budget and advance the
            # rotating cursor before client.get() so non-matching tasks cannot fan out.
            self._cold_probe_cursor = key
            cold_probes += 1
            attempted += 1
            try:
                task = self.client.get(res["task_id"])
            except DispatchError:
                continue
            if not self._matches_pool(task) or task.get("status") != Status.SUSPENDED:
                continue
            fleet = _parse_fleet_body_handle(res.get("session_handle"))
            local_sid = _parse_local_body_handle(res.get("session_handle"))
            if fleet is None and local_sid is None:
                continue
            existing_token = res.get("cooling_token")
            foreign_seen: dict[str, tuple[str, float]] = getattr(self, "_foreign_cooling_seen", {})
            self._foreign_cooling_seen = foreign_seen
            orphan_grace_s = float(getattr(self, "_orphan_cooling_grace_seconds", 120.0))
            if isinstance(existing_token, str) and existing_token:
                if owned_tokens.get(key) == existing_token:
                    cold_cooling_token: str | None = existing_token
                else:
                    # Never steal a live concurrent supervisor's active cooling_token,
                    # but recover an orphaned claim left behind by a crashed supervisor
                    # or lost HTTP claim response once the token stays unchanged past
                    # the orphan grace window.
                    prev = foreign_seen.get(key)
                    if prev is None or prev[0] != existing_token:
                        first_seen = now
                        raw_updated = res.get("updated_at")
                        if isinstance(raw_updated, (int, float)) and raw_updated > 0:
                            first_seen = min(first_seen, float(raw_updated))
                        elif isinstance(raw_updated, str) and raw_updated.strip():
                            try:
                                from datetime import datetime

                                parsed_ts = datetime.fromisoformat(
                                    raw_updated.strip().replace("Z", "+00:00")
                                ).timestamp()
                                first_seen = min(first_seen, parsed_ts)
                            except ValueError:
                                pass
                        foreign_seen[key] = (existing_token, first_seen)
                    else:
                        first_seen = prev[1]
                    if (now - first_seen) < orphan_grace_s:
                        self._cold_retry_after[key] = min(now + 60.0, first_seen + orphan_grace_s)
                        continue
                    cold_cooling_token = existing_token
            else:
                foreign_seen.pop(key, None)
                cold_cooling_token = None
            verdict: Any = tracking.UNKNOWN
            try:
                if fleet is not None:
                    verdict = self.fleet_verdict_fn(*fleet)
                elif local_sid is not None:
                    verdict = self.local_body_verdict_fn(local_sid)
            except Exception:
                log.exception("failed to probe cold reservation %s", key)
                self._cold_retry_after[key] = now + 60.0
                continue
            if cold_cooling_token is None:
                if verdict != tracking.LIVE:
                    # Confirmed non-live (GONE or UNKNOWN) with no pending cooling guard:
                    # back off so idle cold reservations do not re-probe every cycle.
                    self._cold_retry_after[key] = now + 300.0
                    continue
                claimed = self._claim_cooling(res, task)
                cold_cooling_token = claimed if isinstance(claimed, str) else None
                if cold_cooling_token is None:
                    self._cold_retry_after[key] = now + 60.0
                    continue
                owned_tokens[key] = cold_cooling_token
            stopped = verdict == tracking.GONE
            if not stopped:
                active_cooling.add(key)
                try:
                    if fleet is not None:
                        stopped = (
                            self.fleet_verdict_fn(*fleet) == tracking.GONE or self.fleet_cold_fn(*fleet)
                        )
                    elif local_sid is not None:
                        stopped = (
                            self.local_body_verdict_fn(local_sid) == tracking.GONE
                            or self.local_cold_fn(local_sid)
                        )
                except Exception:
                    log.exception("failed to re-stop still-live cold reservation %s", key)
                finally:
                    active_cooling.discard(key)
            if not stopped:
                self._retain_terminal_startup(res, task, "cold re-stop outcome unproven; guard retained")
                self._cold_retry_after[key] = now + 60.0
                continue
            try:
                self.client.record_cold(
                    key,
                    release_exclusive=bool(task.get("awaiting_steer")),
                    startup_revision=res.get("startup_revision"),
                    cooling_token=cold_cooling_token,
                )
            except DispatchError:
                log.exception("failed to clear cold cooling guard %s; guard retained", key)
                self._cold_retry_after[key] = now + 60.0
                continue
            owned_tokens.pop(key, None)
            foreign_seen.pop(key, None)
            self._cold_retry_after[key] = now + 300.0
            cooled += 1
            log.info("reconciled cold body for task %s (%s)", task.get("id"), key)
        return cooled

    def _forget_dormant(self, key: str) -> None:
        self._dormant_since.pop(key, None)
        self._dormant_body.pop(key, None)

    def _dormant_grace_elapsed(
        self, key: str, res: dict[str, Any], task: dict[str, Any], now: float,
    ) -> bool:
        """Whether this body has stayed suspended for the whole grace window.

        The window restarts for a new body incarnation, task generation or
        suspension (``suspended_at``), so a replaced worker or any resume,
        observed or not, never inherits earlier elapsed time.
        """
        body = (
            res.get("startup_revision"), res.get("session_handle"),
            (task.get("generation"), task.get("suspended_at")),
        )
        if self._dormant_body.get(key) != body:
            self._dormant_body[key] = body
            self._dormant_since[key] = now
        since = self._dormant_since.setdefault(key, now)
        return now - since >= self.dormant_grace_seconds

    def _dormant_body_gone(self, fleet: tuple[str, str] | None, local_sid: str | None) -> bool:
        from . import tracking

        try:
            if fleet is not None:
                return bool(self.fleet_verdict_fn(*fleet) == tracking.GONE)
            if local_sid is not None:
                return bool(self.local_body_verdict_fn(local_sid) == tracking.GONE)
        except Exception:
            log.exception("dormant body liveness probe failed")
        return False

    def _claim_cooling(
        self, reservation: dict[str, Any], task: dict[str, Any], *, body_gone: bool = False,
        report_wake_exclusion: bool = False,
    ) -> str | object | None:
        if reservation.get("startup_complete") is not True:
            self._retain_terminal_startup(reservation, task)
            return None
        try:
            claim_kwargs: dict[str, Any] = {"body_gone": True} if body_gone else {}
            # The coordinator owns validation of absent/malformed fields.
            revision: Any = reservation.get("startup_revision")
            handle: Any = reservation.get("session_handle")
            current = self.client.claim_spawn_cooling(
                reservation["key"], startup_revision=revision,
                session_handle=handle, state=reservation["state"],
                **claim_kwargs,
            )
        except DispatchError as exc:
            if report_wake_exclusion and _WAKE_EXCLUSION_TEXT in str(exc):
                log.info("owner wake excludes cooling %s; probing body", reservation["key"])
                return _WAKE_EXCLUDED
            log.exception("failed to acquire cooling guard for %s", reservation["key"])
            return None
        token = current.get("cooling_token")
        if (
            isinstance(token, str) and token
            and current.get("state") == reservation["state"]
            and current.get("startup_complete") is True
            and current.get("startup_revision") == reservation.get("startup_revision")
            and current.get("session_handle") == reservation.get("session_handle")
        ):
            return token
        self._retain_terminal_startup(reservation, task, "cooling guard read-back unproven")
        return None

    def _cold_reservation_has_live_process(self, reservation: dict[str, Any], task: dict[str, Any]) -> bool:
        if reservation.get("startup_complete") is not True:
            self._retain_terminal_startup(reservation, task)
            return True
        if task.get("status") in Status.TERMINAL:
            return not self._fence_terminal_startup(reservation, task)
        try:
            current = self.client.get_reservation(reservation["key"])
        except DispatchError as exc:
            self._retain_terminal_startup(reservation, task, str(exc))
            return True
        return not (
            current.get("state") == SpawnState.COLD
            and current.get("startup_complete") is True
            and current.get("cooling_token") is None
            and current.get("startup_revision") == reservation.get("startup_revision")
            and current.get("session_handle") == reservation.get("session_handle")
        )

    def _fence_terminal_startup(self, reservation: dict[str, Any], task: dict[str, Any]) -> bool:
        if reservation.get("startup_fenced") is True:
            return True
        try:
            revision: Any = reservation.get("startup_revision")
            fenced = self.client.fence_spawn_startup(reservation["key"], startup_revision=revision)
        except DispatchError as exc:
            self._retain_terminal_startup(reservation, task, str(exc))
            return False
        if (
            fenced.get("startup_fenced") is True
            and fenced.get("startup_revision") == reservation.get("startup_revision")
            and fenced.get("session_handle") == reservation.get("session_handle")
        ):
            return True
        self._retain_terminal_startup(reservation, task, "startup fence read-back unproven")
        return False

    def _retain_terminal_startup(
        self, reservation: dict[str, Any], task: dict[str, Any], reason: str = "startup incomplete",
    ) -> None:
        if reservation["key"] not in self._terminal_startup_blocks:
            log.warning(
                "terminal task %s retains unresolved startup %s; "
                "capacity remains occupied until startup is reconciled (%s)",
                task["id"], reservation["key"], reason,
            )
            self._terminal_startup_blocks.add(reservation["key"])
