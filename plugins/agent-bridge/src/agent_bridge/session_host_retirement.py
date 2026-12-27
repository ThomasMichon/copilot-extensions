"""Retire far-side Session Host records only once their stop is confirmed.

A remote (CodeSpace, container or mesh) launch's processes live on the far
side, so its durable record is the bridge's only handle on them. A reap
therefore marks the record ``retiring`` and keeps it until the Host-owned stop
(``session_host.remote_stop``) proves that exact launch gone; only then is the
record retired, by the same commit-time compare-and-set as every other launch
mutation. A pending, failed or unschedulable stop keeps the record, and this
mixin remembers it as an outstanding retirement that the heartbeat retries with
bounded backoff -- including an orphan with no session, and a record a
restarted daemon finds already marked ``retiring``. As before this change, the
far-side stop is also made for a record another launch has since replaced.
The marker is final: the commit-time fence refuses any replacement that would
clear it, so a recovery that read the launch before it was marked cannot
re-adopt it, and a durable row for the same launch without the marker is
treated as a re-adoption whose Host is not stopped. Both the heartbeat attempt
and a resume finishing the retirement are admitted by one check against a
strict durable read (:meth:`_RemoteRetirementMixin._admit_far_side_stop`): a
re-adopted row is never torn down, stopped or retired, and a resume then stays
pending.

Before each stop, the forward and relay supervisors this daemon still holds
for the launch are torn down: a retirement another writer marked (finished by
the heartbeat or by a resume) leaves them installed here, and a later launch
would otherwise overwrite their handles while their SSH processes and relay
listeners keep running. Only handles installed while a strict durable read
shows that launch's own ``retiring`` row are taken (a replacement is admitted
only once that row is retired); they are detached by object identity, so a
replacement's handles are kept, and killed outside the index lock, before the
retirement releases the launch's targets.

A retiring container or CodeSpace launch also keeps its same-machine target
lock until that confirmed stop releases it. A restarted daemon re-acquires that
lock before admission opens and on each later pass, without adopting the
launch, so another session or a local CLI cannot take the venue in between. A
lock another live process already holds is left to it.

Each attempt can wake a stopped CodeSpace, so an exact launch gets at most
:data:`_RETRY_ATTEMPTS` attempts per daemon lifetime. After that its identity is
marked exhausted: noting it again (a later prune or sweep) does not reset the
count. The record itself stays as the cleanup obligation for the next daemon or
an explicit end, whose verified stop runs under the session's launch lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from .session_host.host_index import is_retiring, launch_identity
from .session_launch_lock import detached_context, launch_lock_scope
from .session_manager import log

if TYPE_CHECKING:
    from .session_manager import SessionManager

# Six attempts, 30 s apart at first and doubling: about 15 minutes in all.
_RETRY_BASE_S = 30.0
_RETRY_ATTEMPTS = 6
_ABSENT = object()


@dataclass
class _Retirement:
    rec: Any
    attempts: int = 0
    due: float = 0.0  # monotonic; ``math.inf`` while a stop is in flight


class _RetirementBook:
    """Outstanding retirements by session, compared by launch identity.

    Safe to use from a worker thread (the stranded-host sweep runs in one).
    """

    def __init__(self) -> None:
        self._entries: dict[str, _Retirement] = {}
        self._exhausted: set[tuple[object, ...] | None] = set()
        self._lock = threading.Lock()

    def _entry(self, rec: Any) -> _Retirement | None:
        entry = self._entries.get(rec.session_id)
        if entry is None or launch_identity(entry.rec) != launch_identity(rec):
            return None
        return entry

    def note(self, rec: Any) -> bool:
        """Remember ``rec``'s retirement; ``False`` once its attempts are exhausted."""
        with self._lock:
            if launch_identity(rec) in self._exhausted:
                return False
            if self._entry(rec) is None:
                self._entries[rec.session_id] = _Retirement(rec)
            return True

    def started(self, rec: Any) -> bool:
        """Claim ``rec``'s next attempt; ``False`` if none is outstanding or one is in flight."""
        with self._lock:
            entry = self._entry(rec)
            if entry is None or entry.due == math.inf:
                return False
            entry.due = math.inf
            return True

    def pending(self, rec: Any) -> bool:
        with self._lock:
            return self._entry(rec) is not None

    def forget(self, rec: Any) -> None:
        """Drop ``rec``'s retirement: another operation confirmed and retired it."""
        with self._lock:
            if self._entry(rec) is not None:
                del self._entries[rec.session_id]
            self._exhausted.discard(launch_identity(rec))

    def settle(self, rec: Any, *, done: bool, now: float) -> int | None:
        """Drop a done entry or back it off; the attempt count when abandoned."""
        with self._lock:
            entry = self._entry(rec)
            if entry is None:
                return None
            if done:
                del self._entries[rec.session_id]
                return None
            entry.attempts += 1
            if entry.attempts >= _RETRY_ATTEMPTS:
                del self._entries[rec.session_id]
                self._exhausted.add(launch_identity(rec))
                return entry.attempts
            entry.due = now + _RETRY_BASE_S * 2 ** (entry.attempts - 1)
            return None

    def due(self, now: float) -> list[Any]:
        with self._lock:
            return [entry.rec for entry in self._entries.values() if entry.due <= now]


def _readopted(current: Any, rec: Any) -> bool:
    """Whether ``current`` is a live record for ``rec``'s far-side Host.

    Only a durable row still marked ``retiring`` is this retirement's to
    stop: a recovery rebuilds the same launch identity (nonce, PIDs and
    creation time), so an unmarked row with ``rec``'s identity is a
    re-adoption, not the launch this retirement marked.
    """
    if launch_identity(current) == launch_identity(rec):
        return not is_retiring(current)
    nonce = str(getattr(rec, "nonce", "") or "")
    if nonce or getattr(current, "nonce", ""):
        return nonce == str(getattr(current, "nonce", "") or "")
    pids = (getattr(rec, "host_pid", None), getattr(rec, "child_pid", None))
    return pids == (getattr(current, "host_pid", None), getattr(current, "child_pid", None))


def _launch_scope(session: Any) -> contextlib.AbstractAsyncContextManager[None]:
    """``session``'s launch lock; an orphan record has no session and no lock.

    An orphan's retirement is still fenced by the index compare-and-set.
    """
    return contextlib.nullcontext() if session is None else launch_lock_scope(session)


class _RemoteRetirementMixin:
    """Outstanding far-side retirements and their heartbeat retry."""

    _remote_retirements: _RetirementBook | None = None

    def _retirement_book(self) -> _RetirementBook:
        book = self._remote_retirements
        if book is None:
            # ``dict.setdefault`` is atomic: concurrent first callers share one book.
            book = cast("_RetirementBook", vars(self).setdefault(
                "_remote_retirements", _RetirementBook(),
            ))
        return book

    def _remote_retirement_due(self, now: float | None = None) -> bool:
        book = self._remote_retirements
        return book is not None and bool(book.due(time.monotonic() if now is None else now))

    def _note_remote_retirement(self, rec: Any) -> bool:
        """Record ``rec`` as an outstanding retirement; ``False`` once exhausted."""
        return self._retirement_book().note(rec)

    def _schedule_remote_reap(self, rec: Any, reason: str) -> None:
        """Stop ``rec``'s far-side Host in the background, then retire its record.

        ``rec`` is already marked ``retiring``. Without a running loop the
        retirement waits for the heartbeat's retry.
        """
        if self._note_remote_retirement(rec):
            self._start_remote_retirement(rec)
            return
        log.warning(
            "Remote Session Host stop for session %s stays unconfirmed after the "
            "attempt cap (%s); keeping its record for the next daemon or an "
            "explicit end", rec.session_id, reason,
        )

    def _start_remote_retirement(self, rec: Any) -> bool:
        self = cast("SessionManager", self)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        if not self._retirement_book().started(rec):
            return False
        # A detached context: the task outlives the operation spawning it, so
        # it takes the session's launch lock itself rather than inherit a hold.
        task = detached_context().run(
            loop.create_task, self._remote_retirement(rec), name=f"remote-reap:{rec.session_id}",
        )
        self._remote_reap_tasks.add(task)
        task.add_done_callback(self._remote_reap_tasks.discard)
        return True

    async def _remote_retirement(self, rec: Any) -> None:
        """One attempt: stop ``rec``'s far-side launch, then retire exactly ``rec``.

        Runs under the session's launch lock, so no operation of this daemon
        relaunches the session meanwhile. The far-side stop is bound to
        ``rec``'s own launch, so it also runs when the record is already gone
        or another launch replaced it; only a later re-adoption of the same
        far-side Host -- an unmarked row for it, even one with ``rec``'s own
        identity (:func:`_readopted`) -- cancels it. The attempt is admitted
        by :meth:`_admit_far_side_stop`, against a strict durable read rather
        than this daemon's cache, so another writer's adoption is seen; an
        unreadable index leaves the attempt pending. The session's container
        and CodeSpace locks are released with the retirement, and only when
        no other launch is indexed (that launch owns them).
        """
        self = cast("SessionManager", self)
        from .session_host_launch_fence import LaunchFencePendingError

        sid = rec.session_id
        done = False
        try:
            async with _launch_scope(self._sessions.get(sid)):
                if not self._retirement_book().pending(rec):
                    return  # finished by the operation that held the lock
                try:
                    admitted = await self._admit_far_side_stop(rec)
                except LaunchFencePendingError as exc:
                    log.warning(
                        "Remote Session Host stop for %s cannot read its launch "
                        "record (%s); retrying", sid, exc.reason,
                    )
                    return
                if not admitted:
                    done = True  # a later operation adopted this far-side Host again
                    return
                endpoint = getattr(rec, "endpoint", None) or {}
                try:
                    stopped = await self._remote_reap_far_side(rec, endpoint)
                except Exception as exc:
                    log.warning("Remote Session Host stop failed for session %s (%s)",
                                sid, type(exc).__name__)
                    return
                if not stopped:
                    return
                if not self._retirement_book().pending(rec):
                    # Another operation (a resume under a newer session object)
                    # retired it and released its targets meanwhile; a launch
                    # since may hold them now.
                    done = True
                    return
                def retired() -> None:
                    # Settled with the commit, so a cancellation re-raised
                    # after it leaves no stale retry obligation.
                    nonlocal done
                    self._release_launch_targets(sid)
                    done = True

                try:
                    # ``False``: another launch is indexed and keeps its targets.
                    await self._retire_index_launch_off_loop(
                        rec, apply=retired, confirmed_stop=True,
                    )
                    done = True
                except LaunchFencePendingError as exc:
                    log.warning(
                        "Remote Session Host for %s is stopped but its record "
                        "retirement was not admitted (%s); retrying", sid, exc.reason,
                    )
        finally:
            abandoned = self._retirement_book().settle(
                rec, done=done, now=time.monotonic(),
            )
            if abandoned is not None:
                log.warning(
                    "Remote Session Host stop for session %s is still unconfirmed "
                    "after %d attempts; keeping its record for the next daemon or "
                    "an explicit end", sid, abandoned,
                )

    async def _admit_far_side_stop(self, rec: Any) -> bool:
        """Admit a stop of ``rec``'s far-side launch; ``False`` when re-adopted.

        The one admission for the heartbeat attempt and a resume finishing
        the retirement, taken from a strict durable read
        (:meth:`_admitted_record`) before any teardown, stop or retirement.
        A fresh row that re-adopts ``rec``'s far-side Host (:func:`_readopted`)
        returns ``False`` and touches nothing: its Host, handles, record and
        targets belong to the adopting operation. Otherwise a standing
        retiring row keeps its venue (``reserve_retiring_target``) and this
        daemon's forward and relays for ``rec``'s launch are torn down
        (:meth:`_stop_retiring_handles`), both against that same read with no
        await since; the read itself runs off the event loop. An unreadable
        index raises :class:`LaunchFencePendingError`.
        """
        self = cast("SessionManager", self)
        from .session_host_recovery_outcomes import reserve_retiring_target

        current = await self._admitted_record_off_loop(rec.session_id)
        if current is not None and _readopted(current, rec):
            return False
        reserve_retiring_target(self, current)
        self._stop_retiring_handles(rec, current)
        return True

    def _superseded_launch_map(self) -> dict[str, Any]:
        table = vars(self).get("_superseded_launches")
        if not isinstance(table, dict):
            table = vars(self).setdefault("_superseded_launches", {})
        return cast("dict[str, Any]", table)

    def _note_superseded_launch(self, session_id: str, baseline: Any) -> None:
        """Retain the pre-supersession baseline when the refused op targeted it.

        A stale operation targeting an older launch (e.g. a background
        retirement finishing an old launch after a replacement was locally
        registered) must not overwrite or poison the replacement's baseline.
        """
        self = cast("SessionManager", self)
        local_baseline = getattr(self._host_index, "local_baseline", None)
        if callable(local_baseline):
            known = local_baseline(session_id)
            if known is not None and (
                baseline is None
                or launch_identity(baseline) != launch_identity(known)
                or is_retiring(baseline) != is_retiring(known)
            ):
                return
        self._superseded_launch_map().setdefault(
            session_id, _ABSENT if baseline is None else baseline,
        )

    def _clear_superseded_launch(self, session_id: str) -> None:
        """Clear superseded lifecycle state once this daemon legitimately owns ``session_id``."""
        table = vars(self).get("_superseded_launches")
        if isinstance(table, dict):
            table.pop(session_id, None)

    def _note_adopted_launch(self, rec: Any) -> None:
        """Record a launch this daemon legitimately reattached or registered."""
        self = cast("SessionManager", self)
        sid = getattr(rec, "session_id", None)
        if not isinstance(sid, str) or not sid:
            return
        setter = getattr(self._host_index, "set_local_baseline", None)
        if callable(setter):
            setter(rec)
        self._clear_superseded_launch(sid)

    async def _recover_dead_owner_claim(self, session_id: str, expected: Any) -> Any:
        """Recover a dead predecessor's unchanged claim via the index writer."""
        self = cast("SessionManager", self)
        from single_instance_lease import AlreadyRunningError
        from .session_host.host_index import ClaimConflict, HostIndexFenceError
        from .session_host.host_inventory import HostInventoryError
        from .session_host.index_writer import IndexJob, run_index_job
        from .session_host_launch_fence import LaunchFencePendingError

        index = self._host_index
        owner = getattr(self, "_generation_id", "") or ""
        if index is None or not owner or not callable(getattr(index, "recover_dead_claim", None)):
            self._note_superseded_launch(session_id, expected)
            raise LaunchFencePendingError(session_id, "superseded", standing=expected)
        try:
            claimed = await run_index_job(
                IndexJob(
                    index, "recover_dead_claim", (session_id,),
                    {"generation": owner, "owner_pid": os.getpid(), "expected": expected},
                ),
                f"Session Host dead-owner claim recovery for {session_id}",
            )
        except ClaimConflict:
            self._note_superseded_launch(session_id, expected)
            raise LaunchFencePendingError(session_id, "superseded", standing=expected) from None
        except HostInventoryError as exc:
            if "changed before claim" in str(exc):
                self._note_superseded_launch(session_id, expected)
                raise LaunchFencePendingError(
                    session_id, "superseded", standing=index.get(session_id),
                ) from None
            raise LaunchFencePendingError(session_id, "read") from None
        except KeyError:
            return None
        except (HostIndexFenceError, AlreadyRunningError, OSError):
            raise LaunchFencePendingError(session_id, "lock") from None
        return claimed

    async def _admit_lifecycle_launch(self, session_id: str, *, strict: bool = True) -> Any:
        """Strictly read ``session_id``'s launch before an idle reap or explicit end.

        When ``strict`` is ``True`` (idle reap and explicit end), reads the
        durable index under its cross-process lock rather than trusting this
        daemon's in-memory cache (:meth:`HostIndex.get`). An unreadable or
        locked index raises :class:`LaunchFencePendingError` so the session,
        handles and target locks stay retained and no far-side stop is sent.
        Compares against this instance's per-session baseline (retained
        independently of whole-file cache refreshes from unrelated sessions'
        admissions) so re-adopted, replaced, or foreign-claimed Hosts stay
        refused from the first attempt across retries. An unchanged claim still
        held by a dead predecessor (e.g. a dormant session skipped on startup
        after an unclean restart) is recovered through :meth:`HostIndex.claim`;
        a live foreign owner raises :class:`LaunchFencePendingError`.
        """
        self = cast("SessionManager", self)
        from .session_host_launch_fence import LaunchFencePendingError

        session = self._sessions.get(session_id)
        await self._await_hosted_reap(session_id, getattr(session, "_lifecycle_lock", None))

        index = self._host_index
        if index is None:
            return None
        if not strict:
            return index.get(session_id)
        superseded = self._superseded_launch_map()
        local_baseline = getattr(index, "local_baseline", None)
        known = local_baseline(session_id) if callable(local_baseline) else index.get(session_id)
        baseline = superseded[session_id] if session_id in superseded else known
        current = await self._admitted_record_off_loop(session_id)
        if current is None:
            superseded.pop(session_id, None)
            return None
        if baseline is _ABSENT:
            raise LaunchFencePendingError(session_id, "superseded", standing=current)
        if baseline is not None and (
            launch_identity(current) != launch_identity(baseline)
            or (is_retiring(baseline) and not is_retiring(current))
        ):
            superseded[session_id] = baseline
            raise LaunchFencePendingError(session_id, "superseded", standing=current)
        owner = getattr(self, "_generation_id", "") or ""
        if current.owner_generation and current.owner_generation != owner:
            if baseline is None or current.owner_generation != baseline.owner_generation:
                superseded.setdefault(session_id, _ABSENT if baseline is None else baseline)
                raise LaunchFencePendingError(session_id, "superseded", standing=current)
            recovered = await self._recover_dead_owner_claim(session_id, current)
            if recovered is None:
                superseded.pop(session_id, None)
                return None
            superseded.pop(session_id, None)
            return recovered
        return current

    def _stop_retiring_handles(self, rec: Any, current: Any) -> None:
        """Tear down this daemon's forward and relays for ``rec``'s retiring launch.

        ``current`` is the session's row from a strict durable read with no
        await since, already admitted by :meth:`_admit_far_side_stop`. The
        handles installed now are ``rec``'s only while that
        row is ``rec``'s own launch still marked ``retiring``: a replacement is
        admitted only once that row is retired, and a launch installs its
        handles before its row is indexed. An absent row, a different launch
        or a re-adopted one therefore leaves every handle to its own
        operation. The captured handles are detached by object identity, so
        a replacement installed later keeps its entries, and killed at once:
        outside the index lock and before the retirement releases ``rec``'s
        targets, so a later launch never overwrites a running supervisor.
        """
        self = cast("SessionManager", self)
        from .session_host_recovery_outcomes import capture_launch_handles

        if (
            current is None
            or launch_identity(current) != launch_identity(rec)
            or not is_retiring(current)
        ):
            return
        sid = rec.session_id
        handles = capture_launch_handles(self, sid)
        if handles == (None, ()):
            return
        log.info("Stopping the forward and relays of retiring Session Host launch "
                 "for session %s", sid)
        self._detach_launch_handles(sid, *handles)
        self._kill_launch_handles_sync(*handles)

    async def _finish_remote_retirement(self, rec: Any) -> bool:
        """Stop ``rec``'s far-side launch now and retire exactly its record.

        For an operation that already holds the session's launch lock (an
        explicit resume), so a session is never left unresumable once the
        background attempts are exhausted. It is admitted by the same check
        as the heartbeat (:meth:`_admit_far_side_stop`), so a fresh row that
        re-adopted ``rec``'s far-side Host is never torn down, stopped or
        retired. ``False``: the index is unreadable, the Host was re-adopted
        (the next resume reattaches it), the stop is still unconfirmed, or
        another launch was indexed during the stop (it keeps its record and
        targets, and the resume must not proceed as if none were indexed).
        The outstanding retirement is kept unless this one retired ``rec``.
        """
        self = cast("SessionManager", self)
        try:
            if not await self._admit_far_side_stop(rec):
                log.warning(
                    "Remote Session Host for %s was adopted again by another "
                    "writer; leaving the resume pending", rec.session_id,
                )
                return False
            if not await self._remote_reap_far_side(rec, getattr(rec, "endpoint", None) or {}):
                return False
            def settle() -> None:
                # With the commit, so a cancellation re-raised after it leaves
                # no stale retry obligation.
                self._release_launch_targets(rec.session_id)
                self._retirement_book().forget(rec)

            retired = await self._retire_index_launch_off_loop(
                rec, apply=settle, confirmed_stop=True,
            )
        except Exception as exc:  # LaunchFencePendingError included
            log.warning("Remote Session Host retirement for %s did not complete (%s)",
                        rec.session_id, type(exc).__name__)
            return False
        if not retired:
            log.warning(
                "Remote Session Host for %s is stopped but another launch was "
                "indexed meanwhile; leaving the resume pending", rec.session_id,
            )
            return False
        return True

    async def retry_remote_retirements(self) -> int:
        """Restart each due far-side stop whose session is not mid-operation."""
        self = cast("SessionManager", self)
        book = self._remote_retirements
        if book is None:
            return 0
        started = 0
        for rec in book.due(time.monotonic()):
            if self._launch_lock_busy(rec.session_id):
                continue
            if self._start_remote_retirement(rec):
                started += 1
        return started
