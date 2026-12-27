"""Durable index of live Session Hosts, keyed by session id.

The reattach story (goal 3) needs the frontend to know, after a restart, *which*
Session Hosts are still alive and how to reach them -- without respawning a child
for a session whose host survived. This module is that durable map.

It is deliberately **self-contained** (its own JSON file under the agent-bridge
state dir, atomic-replace writes) rather than a new column in the frontend's
SQLite schema, so it is additive and carries no migration. The cutover
(Phase 2) reads it on startup: for each record whose host process is still
alive, reconnect via ``SessionHostClient``; prune the rest.

Records are transport addressing only -- no ACP semantics, no conversation
state (that stays in the frontend event log). ``host_version`` (the agent-bridge
build) and ``protocol_version`` (the wire-envelope generation) are carried so the
Phase-4 version-mux can route a session to the host generation that owns it and
tell whether this frontend can still speak its wire (see ``version_mux``).
The record and its strict row decoding live in :mod:`.host_record`; this
module re-exports the public names.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from single_instance_lease import AlreadyRunningError, SingleInstance
from zdd.claims import ClaimConflict, decide_acquire

from . import host_record_v2
from .host_index_cache import _READ_ERRORS, _IndexCache, _Txn
from .host_inventory import HostInventory, HostInventoryError, strict_index_hosts
from .host_record import (
    HostIndexFenceError,
    HostRecord,
    _create_root,
    _decode_record,
    _launch_posture_kept,
    _private_root,
    _published,
    _same_local_retirement,
    is_retiring,
    launch_identity,
)
from .index_writer import (
    acquire_by,
    critical_section,
    job_expired,
    lock_deadline,
    process_lock,
    warn_if_on_loop,
)

__all__ = [
    "ClaimConflict", "HostIndex", "HostIndexFenceError", "HostRecord", "is_retiring",
    "launch_identity",
]

log = logging.getLogger(__name__)


class HostIndex(_IndexCache):
    """Atomic, JSON-backed ``session_id -> HostRecord`` map.

    **Cross-process write safety (PR #4543 review).** The old and new
    daemon generations each hold their own in-process ``HostIndex`` instance
    over the *same* on-disk file during a cutover -- the new one registers
    or updates records for sessions it is adopting/spawning while the old
    one is still draining. Every mutating method therefore acquires an
    exclusive cross-process lock, **reloads the latest on-disk state**
    (never this process's now-possibly-stale in-memory snapshot), applies
    the mutation, flushes and publishes it -- all before releasing the
    lock. Without the reload, a mutation from a
    longer-lived instance (a snapshot taken at process startup) could
    silently overwrite a concurrent write from the other generation.
    Query-only methods (``get``, ``all``, ``live_records``, ...) still read
    the in-process cache directly -- that staleness is the existing,
    accepted tradeoff (a fresher read is always available by constructing
    a new ``HostIndex``); only writes needed this guarantee.

    **Thread safety.** See :mod:`.host_index_cache`: a mutation flushes
    and publishes its own transaction, never the shared cache.
    """

    # How long a mutating call waits for a contending process's lock before
    # giving up. Generous relative to how long one reload+mutate+flush cycle
    # takes (milliseconds), tight enough that a genuinely wedged holder is
    # still noticed quickly rather than hanging a request indefinitely.
    _LOCK_TIMEOUT_S = 5.0
    _LOCK_POLL_S = 0.02

    def __init__(self, path: str | os.PathLike[str], *, load: bool = True) -> None:
        self._path = Path(path)
        self._init_cache()
        # Launches whose refused unconfirmed removal was already logged.
        self._retiring_refusals: set[tuple[object, ...] | None] = set()
        if load:
            self._load()
            self._seed_local_baselines()

    # -- persistence -------------------------------------------------------
    @classmethod
    def provision_root(cls, directory: Path) -> None:
        """Only the creator of the host directory may seed an empty index.

        The directory is private to its owner (0700 on POSIX): a far-side v2
        launch journals its launch secret in the index. Every directory
        created here is durably published (:func:`.host_record._create_root`)
        before the index is seeded.
        """
        if not _create_root(directory):
            return  # A missing index in an existing root is not known to be empty.
        index = cls(directory / "index.json", load=False)
        with index._locked_index(create_parent=False):
            try:
                index._path.lstat()
            except FileNotFoundError:
                index._flush()  # No concurrent registration won the mutex first.

    def _load_or_raise(
        self, *, require_file: bool = False, v2: bool = False,
    ) -> tuple[dict[str, HostRecord], dict[str, Any]]:
        """Like :meth:`_load` (construction, :meth:`refresh`), but raises on a
        read failure of an existing file instead of keeping stale state.

        Every read -- lenient load, read-modify-write and launch fence alike
        -- parses the file with the strict reader :func:`strict_index_hosts`
        shares with the inventory: a duplicate key at any depth, a non-finite
        number or anything but an exact version-1 envelope makes the whole
        file unknown storage, so a fence fails closed and no flush rewrites
        it. ``require_file`` (launch fences) treats a missing file as unknown
        storage too, never as an empty index: only explicit provisioning
        (:meth:`provision_root`, a first :meth:`register`) may create one.
        Returns the decoded records and the undecodable rows; the caller
        decides whether to publish them. Only a ``v2`` reader decodes a
        far-side v2 launch (:func:`_decode_record`), and it publishes only
        :func:`_published` state.
        """
        if not self._path.exists():
            if require_file:
                raise FileNotFoundError("Session Host index is missing")
            return {}, {}
        hosts = strict_index_hosts(self._path.read_bytes())
        records: dict[str, HostRecord] = {}
        undecodable: dict[str, Any] = {}
        for sid, rec in hosts.items():
            record = _decode_record(sid, rec, v2=v2)
            if record is None:
                # Not a launch this build can read, or one filed under another
                # session's key -- never "absent" and never re-keyed by its
                # embedded id: the raw row survives flushes and holds its
                # session's fence closed.
                undecodable[sid] = rec
                continue
            records[sid] = record
        return records, undecodable

    @staticmethod
    def _v2_row(session_id: str, undecodable: dict[str, Any]) -> bool:
        """Whether a far-side v2 launch row is filed under, or names, ``session_id``."""
        return any(
            host_record_v2.is_v2_row(row)
            and (sid == session_id or row.get("session_id") == session_id)
            for sid, row in undecodable.items()
        )

    def _unreadable(self, session_id: str, undecodable: dict[str, Any] | None = None) -> bool:
        """Whether an undecodable row is filed under, or names, ``session_id``."""
        rows = self._undecodable if undecodable is None else undecodable
        return session_id in rows or any(
            isinstance(row, dict) and row.get("session_id") == session_id
            for row in rows.values()
        )

    def _flush(
        self, records: dict[str, HostRecord] | None = None, *,
        undecodable: dict[str, Any] | None = None, durable: bool = False,
    ) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if records is None:
            records = self._records
        if undecodable is None:
            undecodable = self._undecodable
        hosts: dict[str, Any] = {
            sid: row for sid, row in undecodable.items() if sid not in records
        }
        hosts.update((sid, host_record_v2.record_wire(r)) for sid, r in records.items())
        if len(hosts) > len(records) or any(map(host_record_v2.is_v2, records.values())):
            # A v2 journal and its secret, or a row this writer cannot read (it
            # may be one), survive any rewrite as a v2 commit does (I5, I3).
            _private_root(self._path.parent)
            durable = True
        payload = {"version": 1, "hosts": hosts}
        # Atomic replace so a crashed write never corrupts the index.
        fd, tmp = tempfile.mkstemp(dir=str(self._path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                # Never write what the strict reader would refuse to read back.
                json.dump(payload, fh, allow_nan=False)
                if durable:
                    fh.flush()
                    os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        if durable and os.name == "posix":
            # A far-side launch runs only after its journal survives a crash (I5).
            dir_fd = os.open(self._path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)

    @contextmanager
    def _locked_index(self, *, create_parent: bool = True) -> Iterator[None]:
        """Share the existing native mutex between mutation and strict reads.

        This process's threads queue on :func:`.index_writer.process_lock`
        first; the native lease then excludes other processes. Both waits
        share one bound, which for a writer job starts at its submission
        (:func:`.index_writer.lock_deadline`): a job whose bound passed while
        it was queued is refused before it creates anything. The lease wait
        sleep-polls, so an async caller awaits the transaction on the index
        writer (:mod:`.index_writer`).
        """
        warn_if_on_loop("Session Host index")
        lock_name = self._path.name + ".lock"
        deadline = lock_deadline(self._LOCK_TIMEOUT_S)
        gate = process_lock(self._path.parent / lock_name)
        if not acquire_by(gate, deadline):
            raise AlreadyRunningError(self._path.parent / lock_name, os.getpid())
        try:
            if create_parent:
                self._path.parent.mkdir(parents=True, exist_ok=True)
            else:
                from .host_inventory import plain_parents

                plain_parents(self._path.absolute())
            lease = SingleInstance(
                self._path.parent, service="agent-bridge-host-index", lock_name=lock_name,
            )
            while True:
                try:
                    lease.acquire()
                    break
                except AlreadyRunningError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(self._LOCK_POLL_S)
            try:
                with critical_section():
                    yield
            finally:
                lease.release()
        finally:
            gate.release()

    @contextmanager
    def _locked_records(self, *, strict: bool = False) -> Iterator[_Txn]:
        """Read a transaction under the existing mutex; the caller commits only a change.

        A strict read never creates storage: an absent root (the mutex lives
        in it) has no records, so the caller sees an empty map unlocked.
        The transaction's latest state becomes the cache on exit, under the
        mutex (an unlocked empty read only when nothing else published).
        """
        if strict and not self._path.parent.exists():
            seen, txn = self._generation, _Txn({}, {})
            try:
                yield txn
            finally:
                self._publish(txn.latest, txn.undecodable, if_generation=seen)
            return
        with self._locked_index():
            if strict:
                # Do not silently fill absent owner fields or drop unknown records on flush.
                from .host_inventory import read_inventory

                inventory = read_inventory(self._path.absolute(), storage_only=True)
                txn = _Txn(*_published(
                    {record.session_id: record for record in inventory.records}, {},
                ))
            else:
                txn = _Txn(*self._load_or_raise())
            try:
                yield txn
            finally:
                self._publish(txn.latest, txn.undecodable)

    @contextmanager
    def _locked_reload(self) -> Iterator[_Txn]:
        with self._locked_records() as txn:
            yield txn
            self._commit(txn, txn.records)

    def _commit(
        self, txn: _Txn, records: dict[str, HostRecord], *, durable: bool = False,
    ) -> None:
        """Flush ``records`` (with ``txn``'s undecodable rows); only then is it committed."""
        if durable:
            self._flush(records, undecodable=txn.undecodable, durable=True)
        else:
            self._flush(records, undecodable=txn.undecodable)
        txn.committed = records

    def locked_inventory(self) -> HostInventory:
        """Observe fresh strict storage without refreshing cache or flushing."""
        from .host_inventory import read_inventory

        with self._locked_index(create_parent=False):
            return read_inventory(self._path.absolute())

    def assert_inventory_current(self, expected: HostInventory) -> None:
        """Recheck storage identity only; this does not verify a native host."""
        if type(expected) is not HostInventory or not expected.storage_complete:
            raise HostInventoryError("A missing index cannot establish inventory continuity")
        current = self.locked_inventory()
        if (current.file_identity, current._wire) != (expected.file_identity, expected._wire):
            raise HostInventoryError("Host inventory changed after observation")

    # -- mutation ----------------------------------------------------------
    def refresh(self) -> None:
        """Reload the in-memory cache from the latest on-disk state.

        Query methods (``get``/``all``/``live_records``/...) read this
        process's own in-memory snapshot, which can predate a concurrent
        writer's registration -- the other daemon generation during a
        cutover, most importantly. A per-record reload inside :meth:`claim`
        cannot help a scan that needs to *discover* a session id it doesn't
        already know about (PR #4543 review). Call this before any scan
        (like the startup/post-cutover reattach pass) that must see records
        registered after this ``HostIndex`` was constructed. No lock is
        needed for a plain reload: writes are atomic replace, so a reader
        never observes a torn file, only possibly a slightly earlier or
        later complete version. A read that a mutation's publication
        overtook is discarded (that mutation read the file under the lock
        after this refresh began), so a refresh never rolls the cache back.
        """
        self._load()

    def register(self, record: HostRecord) -> None:
        """Register (or update the location/metadata of) a Session Host.

        ``register()`` is never an ownership change -- ``claim()``/
        ``release()``/``release_all()`` are the only ownership mutation
        paths (PR #4543 review). A caller updating an *existing* record's
        location (e.g. refreshing a remote forward's port) may be holding a
        stale in-memory copy whose ``owner_generation``/``owner_pid`` predate
        a concurrent claim; overwriting the durable, just-reloaded ownership
        with that stale copy would silently clobber it. Preserve whatever
        this durable index currently has recorded for ownership when the
        record already exists; a genuinely new record keeps its own
        caller-stamped ownership (the initial-spawn path stamps its own
        generation at registration time). Re-registering the same launch
        keeps its launch posture (:func:`_launch_posture_kept`). The
        transaction's own map is flushed and then published, so a refresh
        from the event loop meanwhile can neither drop the new launch from
        the file nor roll it out of the cache. A session journalled as a
        far-side v2 launch is never overwritten here (:meth:`reserve_launch`
        owns it): that is a ``read`` :class:`HostIndexFenceError`.
        """
        if host_record_v2.is_v2(record):
            raise ValueError("A far-side v2 launch is journalled by reserve_launch")
        with self._locked_reload() as txn:
            if self._v2_row(record.session_id, txn.undecodable):
                raise HostIndexFenceError("read")
            existing = txn.records.get(record.session_id)
            if existing is not None:
                record.owner_generation = existing.owner_generation
                record.owner_pid = existing.owner_pid
                record.extra = _launch_posture_kept(existing, record)
            txn.records = {**txn.records, record.session_id: record}
        self.set_local_baseline(record)

    def register_hosted_startup(self, record: HostRecord, writer: int) -> None:
        from .startup_index import register_hosted_startup

        register_hosted_startup(self, record, writer)

    def remove(self, session_id: str) -> bool:
        """Remove ``session_id``'s record; ``False`` when none was removed.

        A ``retiring`` record (:func:`is_retiring`) is always kept: a
        verified stop names the launch it proved, so it retires through
        :meth:`fenced_launch` (``expected``), :meth:`retire_matching` or
        :meth:`release_exited_local`, never by session id alone, which would
        also delete a replacement indexed after the stop was verified.
        """
        with self._locked_reload() as txn:
            current = txn.records.get(session_id)
            if current is not None and is_retiring(current):
                self._refuse_retiring(current, "a removal")
                return False
            txn.records = {sid: r for sid, r in txn.records.items() if sid != session_id}
        if current is not None:
            self._drop_local_baseline(session_id)
        return current is not None

    def _refuse_retiring(self, current: HostRecord, operation: str) -> None:
        """Note, once per launch, that ``operation`` left a retiring record to its stop."""
        key = launch_identity(current)
        if key not in self._retiring_refusals:
            self._retiring_refusals.add(key)
            log.warning(
                "Session Host record for %s is retiring; %s without its confirmed "
                "stop was refused", current.session_id, operation,
            )

    def fenced_launch(
        self,
        session_id: str,
        expected: HostRecord | None,
        *,
        retire: bool = False,
        replacement: HostRecord | None = None,
        allow_absent: bool = False,
        apply: Callable[[], object] | None = None,
        owner: str | None = None,
        confirmed_stop: bool = False,
        exact_local: bool = False,
    ) -> None:
        """The single commit-time compare-and-set for one launch-bound operation.

        Under the cross-process lock, re-read the durable records (never this
        process's cache) and admit the mutation only while the session's
        launch identity equals ``expected``'s (``None``: still no record) and
        its owner generation is still ``expected``'s or the caller's
        ``owner`` -- a generation that adopted the launch from a proven-dead
        owner fences out the stale one. A ``replacement`` that would clear the
        indexed launch's ``retiring`` marker (:func:`is_retiring`) is refused
        as ``retiring``, whatever ``expected`` says. A ``retire`` of an
        indexed launch carrying that marker is refused as ``retiring`` unless
        the caller verified the launch's stop (``confirmed_stop``): a writer
        that read the launch before another marked it (a recovery finding its
        authority missing) must not delete the record, or release its targets,
        while the retirement's stop is unconfirmed. With ``allow_absent`` an
        already-retired launch is admitted too. An admitted ``retire`` or
        ``replacement`` (which keeps the current record's ownership and
        resume flag) is flushed first; only then does ``apply`` run, still
        under the lock, so it must not await or re-enter this index. Every
        failure raises :class:`HostIndexFenceError` with nothing changed and
        ``apply`` not run. A missing index in an existing root, an unexpected
        envelope or a row for the session that cannot be decoded (including
        one filed under, or naming, another session's key) is a ``read``
        failure, never an absent launch -- except when provisioning a
        session's first launch (``expected`` None with a ``replacement``),
        which may create the file. An absent root proves no launch: a fence
        expecting none seeds it as its creator (:meth:`provision_root`, root
        and empty index together) before taking the lock; any other fence on
        an absent root is a ``read`` failure that creates nothing. A writer
        job whose lock bound passed while it was queued fails as ``lock``
        before any of this.
        """
        if replacement is not None and replacement.session_id != session_id:
            raise ValueError("replacement record is for a different session")
        if replacement is not None and host_record_v2.is_v2(replacement):
            raise ValueError("A far-side v2 launch is journalled by reserve_launch")
        if job_expired(self._LOCK_TIMEOUT_S):
            raise HostIndexFenceError("lock")  # Before provisioning creates anything.
        with ExitStack() as stack:
            if not self._path.parent.exists():
                if expected is not None:
                    raise HostIndexFenceError("read")
                try:
                    type(self).provision_root(self._path.parent)
                except (AlreadyRunningError, OSError, ValueError):
                    raise HostIndexFenceError("flush") from None
            try:
                stack.enter_context(self._locked_index())
            except (AlreadyRunningError, OSError):
                raise HostIndexFenceError("lock") from None
            self._fenced_apply(
                session_id, expected, retire=retire, replacement=replacement,
                allow_absent=allow_absent, apply=apply, owner=owner,
                confirmed_stop=confirmed_stop, exact_local=exact_local,
            )

    def _fenced_apply(
        self,
        session_id: str,
        expected: HostRecord | None,
        *,
        retire: bool,
        replacement: HostRecord | None,
        allow_absent: bool,
        apply: Callable[[], object] | None,
        owner: str | None,
        confirmed_stop: bool,
        exact_local: bool,
    ) -> None:
        provisioning = expected is None and replacement is not None and not retire
        try:
            if provisioning and not self._path.exists():
                # Explicit provisioning of a first launch creates the index.
                txn = _Txn({}, {})
            else:
                txn = _Txn(*self._load_or_raise(require_file=True))
        except _READ_ERRORS:
            raise HostIndexFenceError("read") from None
        try:
            self._fence_commit(
                txn, session_id, expected, retire=retire, replacement=replacement,
                allow_absent=allow_absent, owner=owner, confirmed_stop=confirmed_stop, exact_local=exact_local,
            )
        finally:
            self._publish(txn.latest, txn.undecodable)
        if apply is not None:
            apply()

    def _fence_commit(
        self,
        txn: _Txn,
        session_id: str,
        expected: HostRecord | None,
        *,
        retire: bool,
        replacement: HostRecord | None,
        allow_absent: bool,
        owner: str | None,
        confirmed_stop: bool,
        exact_local: bool,
    ) -> None:
        if self._unreadable(session_id, txn.undecodable):
            raise HostIndexFenceError("read")
        current = txn.read.get(session_id)
        if exact_local and not _same_local_retirement(current, expected):
            raise HostIndexFenceError("superseded", current)
        same = launch_identity(current) == launch_identity(expected)
        if not same and not (allow_absent and current is None):
            raise HostIndexFenceError("superseded", current)
        adopter = current.owner_generation if current is not None else ""
        if adopter and adopter not in {getattr(expected, "owner_generation", ""), owner}:
            # Adopted by another generation since ``expected`` was read.
            raise HostIndexFenceError("superseded", current)
        if (
            expected is not None and is_retiring(expected)
            and current is not None and not is_retiring(current)
        ):
            # Another writer re-adopted this launch with its retiring marker cleared.
            raise HostIndexFenceError("superseded", current)
        if replacement is not None and is_retiring(current) and not is_retiring(replacement):
            # A committed reap decision is final: a writer that read the launch
            # before it was marked (a recovery rebuilding the same identity)
            # must not clear the marker the retirement is acting on.
            raise HostIndexFenceError("retiring", current)
        if retire and current is not None and is_retiring(current) and not confirmed_stop:
            # Only the retirement's own confirmed stop removes the record.
            self._refuse_retiring(current, "a retirement")
            raise HostIndexFenceError("retiring", current)
        remaining: dict[str, HostRecord] | None = None
        # A retired launch is never resurrected; only a first (or still
        # indexed) launch is written.
        if replacement is not None and (current is not None or expected is None):
            stored = replacement
            if current is not None:
                stored = replace(
                    replacement,
                    owner_generation=current.owner_generation,
                    owner_pid=current.owner_pid,
                    resume_on_reattach=current.resume_on_reattach,
                    extra=_launch_posture_kept(current, replacement),
                )
            remaining = {**txn.read, session_id: stored}
        elif retire and current is not None:
            remaining = {sid: r for sid, r in txn.read.items() if sid != session_id}
        if remaining is not None:
            try:
                self._commit(txn, remaining)
            except (OSError, TypeError, ValueError):
                raise HostIndexFenceError("flush") from None
            if replacement is not None and remaining.get(session_id) is not None:
                # Committed: the caller's record now carries the same ownership.
                replacement.owner_generation = stored.owner_generation
                replacement.owner_pid = stored.owner_pid
                replacement.resume_on_reattach = stored.resume_on_reattach
                replacement.extra = stored.extra
                remaining[session_id] = replacement
                self.set_local_baseline(replacement)
        if retire:
            self._drop_local_baseline(session_id)

    def retire_matching(
        self, session_id: str, matches: Callable[[HostRecord], bool], *,
        confirmed_stop: bool = False,
    ) -> bool | None:
        """Remove ``session_id``'s record only while it is still the one ``matches`` chose.

        Both the read and the conditional removal use the strict inventory
        under the cross-process mutex: an unreadable index raises rather than
        reading as absent, and a record another generation registered between
        the match and the removal is kept. ``matches`` runs outside the mutex.
        Neither creates storage: an absent root has no record. A ``retiring``
        record is kept unless the caller verified the stop of the launch
        ``matches`` identifies (``confirmed_stop``); the token covers only
        that exact record. Returns ``None`` without a record, ``False``
        when it does not match, was replaced or is refused, ``True`` once
        removed. Blocking: run it off the event loop.
        """
        with self._locked_records(strict=True) as txn:
            current = txn.read.get(session_id)
            v2_launch = self._v2_row(session_id, txn.undecodable)
        if v2_launch:
            return False  # A far-side v2 launch is not this path's to remove.
        if current is None:
            return None
        if not matches(current):
            return False
        with self._locked_records(strict=True) as txn:
            if txn.read.get(session_id) != current:
                return False
            if is_retiring(current) and not confirmed_stop:
                self._refuse_retiring(current, "a removal")
                return False
            self._commit(txn, {sid: r for sid, r in txn.read.items() if sid != session_id})
        self._drop_local_baseline(session_id)
        return True

    def release_exited_local(
        self, expected: HostRecord, *, settle: Callable[[HostRecord], bool] | None = None,
        inherited_by: str | None = None,
    ) -> bool:
        """Settle only this exact local Host record after both original processes exited.

        The exit check under the lock is itself the verified stop, so a
        ``retiring`` record is removed here too.
        """
        from single_instance_lease.supersession import pid_alive
        from zdd.process_exit import observe_original_exit

        with self._locked_records(strict=inherited_by is not None) as txn:
            current = txn.read.get(expected.session_id)
            if current != expected or current.boundary != "local":
                return False
            if inherited_by is not None:
                self._validate_inherited_owner(current, inherited_by, os.getpid())
                decide_acquire(current, key=current.session_id, generation=inherited_by,
                               owner_pid=os.getpid(), pid_alive=pid_alive)
            for name in ("host", "child"):
                birth = current.extra.get(f"{name}_process_start")
                if not isinstance(birth, str) or not birth or not observe_original_exit(
                    getattr(current, f"{name}_pid"), birth,
                ):
                    return False
            if settle is not None and not settle(current):
                return False
            self._commit(
                txn, {sid: r for sid, r in txn.read.items() if sid != expected.session_id},
            )
        self._drop_local_baseline(expected.session_id)
        return True

    def set_resume_flag(self, session_id: str, value: bool) -> bool:
        """Mark (or clear) a session to receive a 'Resume' nudge on reattach.

        Set during a redeploy's graceful-cancel for a session whose in-flight
        turn we cancelled, so the restarted frontend knows to resume it. Returns
        True if the record existed and was updated.
        """
        with self._locked_reload() as txn:
            rec = txn.records.get(session_id)
            if rec is None or rec.resume_on_reattach == value:
                return False
            txn.records = {**txn.records, session_id: replace(rec, resume_on_reattach=value)}
        return True

    def prune_dead(self, is_alive: Callable[[int], bool]) -> list[HostRecord]:
        """Drop records whose host process is gone. Returns the pruned records.

        A ``retiring`` record is kept for its retirement: a local pid check
        proves nothing about a far-side launch.
        """
        with self._locked_reload() as txn:
            dead = [
                r for r in txn.records.values()
                if not is_retiring(r) and not is_alive(r.host_pid)
            ]
            gone = {r.session_id for r in dead}
            txn.records = {sid: r for sid, r in txn.records.items() if sid not in gone}
        for sid in gone:
            self._drop_local_baseline(sid)
        return dead

    # -- generation-scoped claims (effort agent-bridge-unified-zdd-cutover,
    # Phase 2) --------------------------------------------------------------
    @staticmethod
    def _validate_inherited_owner(rec: HostRecord, generation: str, owner_pid: int) -> None:
        from .version_mux import is_compatible

        if not is_compatible(rec.protocol_version):
            raise HostInventoryError("Incompatible Session Host is not eligible for recovery")
        if (bool(rec.owner_generation) != bool(rec.owner_pid) or rec.owner_pid > 0x7fff_ffff
                or (rec.owner_generation == generation and rec.owner_pid != owner_pid)):
            raise HostInventoryError("Incomplete or inconsistent Session Host owner claim")

    def claim(
        self,
        session_id: str,
        *,
        generation: str,
        owner_pid: int,
        pid_alive: Callable[[int], bool],
        force: bool = False,
        require_owner_fields: bool = False,
        on_acquired: Callable[[HostRecord], None] | None = None,
        expected: HostRecord | None = None,
    ) -> HostRecord:
        """Claim ``session_id`` for ``generation``, or raise :class:`ClaimConflict`.

        A live generation's claim on a record it still owns is refused (the
        exact race this primitive exists to prevent: two daemon generations
        each believing they own the same session-host); a claim whose owning
        generation is provably dead (``pid_alive`` is false for its recorded
        ``owner_pid``) is recovered silently -- no live handshake with the
        dead generation is needed. ``force=True`` overrides a live conflict
        (an explicit operator escape hatch; not used by the normal handoff
        path). Raises ``KeyError`` if no record exists for ``session_id``
        (claiming is about taking over an *existing* record -- use
        :meth:`register` to create one).
        """
        strict = require_owner_fields or expected is not None
        if strict and force:
            raise HostInventoryError("Inherited claims cannot override an existing owner")
        with self._locked_records(strict=strict) as txn:
            if self._v2_row(session_id, txn.undecodable):
                raise HostInventoryError("A far-side v2 launch is not claimed here")
            rec = txn.read[session_id]
            if expected is not None and rec != expected:
                raise HostInventoryError("Session Host changed before claim")
            if strict:
                self._validate_inherited_owner(rec, generation, owner_pid)
            decide_acquire(
                rec, key=session_id, generation=generation, owner_pid=owner_pid,
                pid_alive=pid_alive, force=force,
            )
            acquired = rec.owner_generation != generation or rec.owner_pid != owner_pid
            if acquired:
                rec = replace(rec, owner_generation=generation, owner_pid=owner_pid)
                self._commit(txn, {**txn.read, session_id: rec})
        if acquired and on_acquired is not None:
            on_acquired(rec)
        self.set_local_baseline(rec)
        return rec

    def recover_dead_claim(
        self, session_id: str, *, generation: str, owner_pid: int, expected: HostRecord,
    ) -> HostRecord:
        """Claim an unchanged record from a dead owner (data-only for :class:`IndexJob`)."""
        from agent_remote_driver.session_host.osutil import pid_alive

        if job_expired(self._LOCK_TIMEOUT_S):
            raise HostIndexFenceError("lock")
        return self.claim(
            session_id, generation=generation, owner_pid=owner_pid,
            pid_alive=pid_alive, expected=expected,
        )

    def release(self, session_id: str, generation: str, *, expected: HostRecord | None = None) -> bool:
        """Release ``session_id``'s claim, but only if ``generation`` holds it.

        This is the outgoing generation's exit-contract half of claim/release/
        recover: it releases claims it actually held, one host at a time, as
        it hands off -- never another generation's claim (a stale caller
        racing an already-superseded release must not clobber the new
        owner). Returns True if a release happened.
        """
        with self._locked_records(strict=expected is not None) as txn:
            rec = txn.read.get(session_id)
            if rec is None or rec.owner_generation != generation or (expected is not None and rec != expected):
                return False
            released = replace(rec, owner_generation="", owner_pid=0)
            self._commit(txn, {**txn.read, session_id: released})
        return True

    def release_all(self, generation: str) -> list[str]:
        """Release every claim ``generation`` holds (the exit-contract sweep).

        Called by an outgoing generation as it hands off, so every record it
        held becomes immediately recoverable by the next generation without
        waiting for that generation to notice the owner died. Returns the
        released session ids.
        """
        with self._locked_reload() as txn:
            released = [
                sid for sid, r in txn.records.items() if r.owner_generation == generation
            ]
            txn.records = {
                sid: replace(r, owner_generation="", owner_pid=0) if sid in released else r
                for sid, r in txn.records.items()
            }
        return released

    def claims_owned_by(self, generation: str) -> list[HostRecord]:
        """Records currently claimed by ``generation``."""
        return [r for r in self._records.values() if r.owner_generation == generation]

    def recoverable_claims(
        self, pid_alive: Callable[[int], bool]
    ) -> list[HostRecord]:
        """Records whose owning generation is provably dead (or never claimed).

        Candidates a new generation may claim outright via :meth:`claim`
        without contention -- no live handshake with a dead process required.
        """
        return [
            r for r in self._records.values()
            if not r.owner_generation or not r.owner_pid or not pid_alive(r.owner_pid)
        ]

    def admit(self, session_id: str) -> HostRecord | None:
        """Strictly read one session's launch before a relaunch is admitted.

        Under the cross-process lock, re-read the durable records and return
        the session's indexed launch (``None``: provably none). A missing
        index in an existing root, an unexpected envelope or an undecodable
        row for the session (including a key/ID mismatch naming it, a field
        of the wrong type or mesh markers that disagree, see
        :func:`_decode_record`) raises
        :class:`HostIndexFenceError` (``read``) instead of looking absent, so
        a relaunch never spawns beside -- and later overwrites -- a launch
        this build cannot read. An absent root
        proves no launch (every writer creates the root and its index
        together) and is read without creating anything, unless this process
        still holds the session's launch: that storage was lost, so it is a
        ``read`` failure too. Refreshes the cache :meth:`get` reads.
        """
        if not self._path.parent.exists():
            if session_id in self._records or self._unreadable(session_id):
                raise HostIndexFenceError("read")
            return None
        with ExitStack() as stack:
            try:
                stack.enter_context(self._locked_index())
            except (AlreadyRunningError, OSError):
                raise HostIndexFenceError("lock") from None
            try:
                records, undecodable = self._load_or_raise(require_file=True)
            except _READ_ERRORS:
                raise HostIndexFenceError("read") from None
            self._publish(records, undecodable)
            if self._unreadable(session_id, undecodable):
                raise HostIndexFenceError("read")
            return records.get(session_id)

    # -- far-side v2 launch journal (design sections 6.1 and 11) -----------
    _ADVANCE_FIELDS = frozenset({
        "launch_state", "port", "host_pid", "child_pid", "host_start_ticks", "host_sid",
        "host_generation", "endpoint", "fence_token", "p3_eligible", "host_version",
        "runtime_identity",
    })

    def reserve_launch(self, record: HostRecord) -> HostRecord:
        """Durably journal a far-side v2 launch before it runs (I5).

        ``record`` is a valid ``launching`` v2 record. Under the
        cross-process lock, re-read the durable index and commit it only
        while the session has no record; the index root is provisioned
        private (0700) first. Returns the durable record: ``record`` itself,
        or the one already journalled for the same launch (a retried
        reservation). Refusals raise :class:`HostIndexFenceError` with
        nothing written: ``read`` (the index or a row for the session cannot
        be read), ``retiring`` (the session's launch is being retired),
        ``reserved`` (the session has another launch, v1 or v2, with that
        record as ``current``), ``lock`` or ``flush``. A refusal before the
        lock is a ``ValueError``.
        """
        if not host_record_v2.is_v2(record) or record.launch_state != host_record_v2.LAUNCHING:
            raise ValueError("Only a launching v2 record is reserved")
        host_record_v2.validate(record)
        sid = record.session_id
        with self._v2_transaction(provision=True) as txn:
            current = txn.read.get(sid)
            if current is None and self._unreadable(sid, txn.undecodable):
                raise HostIndexFenceError("read")
            if current is not None:
                if is_retiring(current):
                    raise HostIndexFenceError("retiring", current)
                if host_record_v2.is_v2(current) and current.launch_id == record.launch_id:
                    return current
                raise HostIndexFenceError("reserved", current)
            self._v2_commit(txn, {**txn.read, sid: record})
            return record

    def advance_launch(self, session_id: str, launch_id: str, **changes: Any) -> HostRecord:
        """Move one journalled v2 launch forward; returns its durable record.

        Applies ``changes`` (only the fields a launch learns as it runs) to
        the session's record while it is still the v2 launch ``launch_id``.
        A ``live`` launch never returns to ``launching``, ``p3_eligible``
        only ever becomes false and a committed ``fence_token`` is kept. The
        result must still be a valid v2 record. Refusals raise
        :class:`HostIndexFenceError` with nothing written: ``read``,
        ``superseded`` (no record, or another launch), ``retiring``,
        ``lock`` or ``flush``; an unknown field or a backwards change is a
        ``ValueError``.
        """
        unknown = set(changes) - self._ADVANCE_FIELDS
        if unknown or type(launch_id) is not str:
            raise ValueError("Not a v2 launch advance")
        with self._v2_transaction(provision=False) as txn:
            current = txn.read.get(session_id)
            if current is None and self._unreadable(session_id, txn.undecodable):
                raise HostIndexFenceError("read")
            if (
                current is None or not host_record_v2.is_v2(current)
                or current.launch_id != launch_id
            ):
                raise HostIndexFenceError("superseded", current)
            if is_retiring(current):
                raise HostIndexFenceError("retiring", current)
            if (
                current.launch_state == host_record_v2.LIVE
                and changes.get("launch_state", host_record_v2.LIVE) != host_record_v2.LIVE
            ):
                raise ValueError("A live v2 launch never returns to launching")
            if changes.get("p3_eligible") is True and not current.p3_eligible:
                raise ValueError("p3_eligible never becomes true again")
            if current.fence_token and changes.get("fence_token", current.fence_token) != (
                current.fence_token
            ):
                raise ValueError("A committed fence token is kept")
            updated = replace(current, **changes)
            host_record_v2.validate(updated)
            self._v2_commit(txn, {**txn.read, session_id: updated})
            return updated

    def v2_launches(self) -> dict[str, HostRecord]:
        """Every journalled far-side v2 launch, read strictly under the lock.

        The cache never holds these (:func:`_published`); rediscovery and
        settlement read them here. An absent root has none. An unreadable
        index raises :class:`HostIndexFenceError` (``read``).
        """
        if not self._path.parent.exists():
            return {}
        with self._v2_transaction(provision=False) as txn:
            return {sid: r for sid, r in txn.read.items() if host_record_v2.is_v2(r)}

    @contextmanager
    def _v2_transaction(self, *, provision: bool) -> Iterator[_Txn]:
        """A locked read that decodes v2 launches; it publishes only v1 state.

        A ``provision`` transaction (a reservation) first creates a missing
        root with its empty index (:meth:`provision_root`) and makes the root
        private. A missing index in an existing root is unreadable, as for a
        launch fence: it is not known to be empty.
        """
        if job_expired(self._LOCK_TIMEOUT_S):
            raise HostIndexFenceError("lock")  # Before provisioning creates anything.
        with ExitStack() as stack:
            if provision:
                try:
                    if not self._path.parent.exists():
                        type(self).provision_root(self._path.parent)
                    _private_root(self._path.parent)
                except (AlreadyRunningError, OSError, ValueError):
                    raise HostIndexFenceError("flush") from None
            elif not self._path.parent.exists():
                raise HostIndexFenceError("read")
            try:
                stack.enter_context(self._locked_index(create_parent=provision))
            except (AlreadyRunningError, OSError, HostInventoryError):
                raise HostIndexFenceError("lock") from None
            try:
                txn = _Txn(*self._load_or_raise(require_file=True, v2=True))
            except _READ_ERRORS:
                raise HostIndexFenceError("read") from None
            try:
                yield txn
            finally:
                self._publish(*_published(txn.latest, txn.undecodable))

    def _v2_commit(self, txn: _Txn, records: dict[str, HostRecord]) -> None:
        try:
            self._commit(txn, records, durable=True)
        except (OSError, TypeError, ValueError):
            raise HostIndexFenceError("flush") from None

    # -- query -------------------------------------------------------------
    def get(self, session_id: str) -> HostRecord | None:
        return self._records.get(session_id)

    def all(self) -> list[HostRecord]:
        return list(self._records.values())

    def live_records(self, is_alive: Callable[[int], bool]) -> list[HostRecord]:
        """Records whose host process is currently alive (for reattach)."""
        return [r for r in self._records.values() if is_alive(r.host_pid)]

    def __len__(self) -> int:
        return len(self._records)

    def __contains__(self, session_id: object) -> bool:
        return session_id in self._records
