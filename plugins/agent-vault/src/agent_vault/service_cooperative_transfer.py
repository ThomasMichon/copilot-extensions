"""Cooperative Vault staging and commit for an explicit native transition owner."""

from __future__ import annotations

import os
import posixpath
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from typing import ContextManager, Literal, Protocol

from zdd.private_protocol import Deadline, PeerIdentity, read_frame, write_frame
from zdd.private_receiver import GuardedChannel

from . import serving_context
from .rendezvous import Endpoint, is_local_native_endpoint
from .service_cooperative_readiness import _slot_evidence
from .service_handoff import peer_identity
from .service_unix_alias import socket_identity

_CONTRACT = "agent-vault.cooperative-prepare"
_VERSION = 1
_RECOVERY_SECONDS = 2.0
Verdict = Literal["committed", "aborted", "refused", "unconfirmed"]
_TransferVerdict = Literal["ready", "restore", "unconfirmed"]
_RouteProof = tuple[str, str, tuple[int, int] | None, tuple[int, int] | None]


def _route_address(endpoint: Endpoint) -> str:
    if endpoint.transport == "pipe":
        return endpoint.address.casefold()
    if os.name == "nt":
        return posixpath.normpath(endpoint.address)
    return os.path.realpath(endpoint.address)


@dataclass(frozen=True)
class Candidate:
    """Selection and process evidence captured by the native owner, not by the peer."""

    peer: PeerIdentity
    endpoint: Endpoint
    generation: str
    selection: str
    context: Literal["windows-interactive", "unix-user"]
    slot_identity: tuple[str, str]
    cache_scope: tuple[str, str]

    def __post_init__(self) -> None:
        if (
            self.endpoint.pid != self.peer.pid
            or not self.generation
            or not self.selection
            or not all(self.slot_identity)
            or not all(self.cache_scope)
            or self.context not in {"windows-interactive", "unix-user"}
            or not is_local_native_endpoint(
                self.endpoint,
                is_windows=self.context == "windows-interactive",
            )
        ):
            raise ValueError("Invalid selected Vault candidate")


def _offer(candidate: Candidate) -> dict[str, object]:
    return {
        "contract": _CONTRACT,
        "version": _VERSION,
        "generation": candidate.generation,
        "selection": candidate.selection,
        "context": candidate.context,
        "endpoint": candidate.endpoint.to_record(),
        "slot_identity": list(candidate.slot_identity),
        "cache_scope": list(candidate.cache_scope),
    }


def attest_candidate(
    channel: GuardedChannel,
    deadline: Deadline,
    *,
    expected_owner: PeerIdentity,
    candidate: Candidate,
    observe_endpoint: Callable[[], Endpoint],
    observe_selection: Callable[[], str],
) -> bool:
    """Reply on a private, already owner-bound channel without opening work admission."""
    channel.check_peer(deadline)
    if channel.peer != expected_owner or peer_identity(os.getpid()) != candidate.peer:
        return False
    offer = read_frame(channel, deadline)
    challenge = offer.get("challenge")
    if (
        not isinstance(challenge, str)
        or not re.fullmatch(r"[0-9a-f]{32}", challenge)
        or type(offer.get("version")) is not int
        or offer != {**_offer(candidate), "challenge": challenge}
    ):
        return False

    def matches() -> bool:
        return (
            observe_endpoint() == candidate.endpoint
            and observe_selection() == candidate.selection
            and _slot_evidence() == (candidate.generation, candidate.slot_identity)
        )

    try:
        if not matches():
            return False
        context, read_scope = serving_context.verify_scoped_primary()
        if not matches():
            return False
    except (OSError, RuntimeError, ValueError):
        return False
    if context != candidate.context or read_scope != candidate.cache_scope:
        return False
    channel.check_peer(deadline)
    write_frame(channel, {**offer, "prepared": True}, deadline)
    return True


def verify_candidate(
    channel: GuardedChannel,
    candidate: Candidate,
    deadline: Deadline,
) -> bool:
    """Accept only the selected process's fresh preparation on its native channel."""
    channel.check_peer(deadline)
    if channel.peer != candidate.peer:
        return False
    offer = {**_offer(candidate), "challenge": uuid.uuid4().hex}
    write_frame(channel, offer, deadline)
    response = read_frame(channel, deadline)
    channel.check_peer(deadline)
    return (
        type(response.get("version")) is int
        and response.get("prepared") is True
        and response == {**offer, "prepared": True}
    )


@dataclass(frozen=True)
class Observation:
    """Distinguish a vacant writer and closed admission from unknown custody."""

    route: Endpoint
    writer: PeerIdentity | Literal["vacant"] | None
    admitted: PeerIdentity | Literal["unknown"] | None
    selection: str


@dataclass(frozen=True)
class PrimaryRead:
    """Verified consumer receipt after writer acquisition, not the preparation reply."""

    candidate: Candidate
    attempt_id: str
    complete_primary: bool
    noninteractive: bool


class TransferOwner(Protocol):
    """Native owner callbacks; never loaded from a wire frame.

    Transfer drains and fences admission, then places the existing writer
    lease in the exact incoming process while both remain non-admitting.
    Publication switches the exact route before enabling incoming admission.
    Restore must settle any incoming lease before reopening the incumbent.
    """

    def fence(self, deadline: Deadline) -> ContextManager[None]: ...
    def observe(self, deadline: Deadline) -> Observation:
        """Bound native readback and all its nested waits by this same deadline."""
        ...

    def authorize(
        self,
        incumbent: Observation,
        successor: Candidate,
        deadline: Deadline,
    ) -> bool:
        """Check fresh consent for this exact pair under the native fence."""
        ...

    def transfer_writer(self, attempt_id: str, deadline: Deadline) -> bool: ...
    def read_primary(
        self,
        candidate: Candidate,
        attempt_id: str,
        deadline: Deadline,
    ) -> PrimaryRead | None:
        """Verify required primary reads on this exact writer acquisition without prompting."""
        ...

    def publish_route(self, deadline: Deadline) -> bool: ...
    def open_admission(self, deadline: Deadline) -> bool: ...
    def restore_incumbent(self, deadline: Deadline) -> bool: ...


class CooperativeTransfer:
    """Keep preparation separate from the single explicitly consented commit.

    The owner serializes its commit callbacks with ordinary startup/selection.
    A failed or ambiguous publication never calls restore or retirement. There
    is no cold-fallback callback. The transaction cannot authorize a launch.
    """

    def __init__(
        self,
        incumbent: Observation,
        candidate: Candidate,
        owner: TransferOwner,
        deadline: Deadline,
    ) -> None:
        if (
            not isinstance(incumbent.writer, PeerIdentity)
            or incumbent.admitted != incumbent.writer
            or incumbent.route.pid != incumbent.writer.pid
            or incumbent.selection != candidate.selection
            or incumbent.writer.pid == candidate.peer.pid
            or incumbent.writer.principal != candidate.peer.principal
            or incumbent.route.installation_id != candidate.endpoint.installation_id
            or incumbent.route.transport != candidate.endpoint.transport
            or not is_local_native_endpoint(
                incumbent.route,
                is_windows=candidate.context == "windows-interactive",
            )
            or _route_address(incumbent.route) == _route_address(candidate.endpoint)
        ):
            raise ValueError("Vault transaction requires distinct bound peers and one incumbent")
        self._incumbent = incumbent
        self._candidate = candidate
        self._owner = owner
        self._deadline = deadline
        self._state: Literal["new", "staging", "staged", "spent"] = "new"
        self._state_lock = Lock()

    def stage(self, channel: GuardedChannel | None) -> bool:
        """A missing/legacy/refusing peer never reaches any owner effect."""
        with self._state_lock:
            if self._state != "new":
                return False
            self._state = "staging"
        try:
            prepared = bool(
                channel is not None
                and self._observe(self._deadline) == self._incumbent
                and verify_candidate(channel, self._candidate, self._deadline)
                and self._observe(self._deadline) == self._incumbent
            )
        except (OSError, RuntimeError, ValueError):
            prepared = False
        with self._state_lock:
            if self._state != "staging":
                return False
            self._state = "staged" if prepared else "spent"
            return prepared

    def abort(self) -> None:
        with self._state_lock:
            self._state = "spent"

    def commit(self, channel: GuardedChannel) -> Verdict:
        with self._state_lock:
            if self._state != "staged":
                return "refused"
            self._state = "spent"
        successor = self._candidate
        effects_started = False
        try:
            with self._owner.fence(self._deadline):
                if (
                    self._observe(self._deadline) != self._incumbent
                    or not verify_candidate(channel, successor, self._deadline)
                    or self._observe(self._deadline) != self._incumbent
                    or self._owner.authorize(self._incumbent, successor, self._deadline)
                    is not True
                    or self._observe(self._deadline) != self._incumbent
                ):
                    return "refused"
                routes = self._route_proof()
                if routes is None:
                    return "refused"
                self._deadline.remaining()
                effects_started = True
                transferred = self._transfer_and_read()
                if transferred == "unconfirmed":
                    return "unconfirmed"
                if transferred == "restore":
                    return self._abort_transfer()
                if self._route_proof() != routes:
                    return "unconfirmed"
                self._deadline.remaining()
                if self._owner.publish_route(self._deadline) is not True:
                    return "unconfirmed"
                published = Observation(
                    successor.endpoint,
                    successor.peer,
                    None,
                    successor.selection,
                )
                if self._observe(self._deadline) != published or self._route_proof() != routes:
                    return "unconfirmed"
                self._deadline.remaining()
                if self._owner.open_admission(self._deadline) is not True:
                    return "unconfirmed"
                landed = Observation(
                    successor.endpoint,
                    successor.peer,
                    successor.peer,
                    successor.selection,
                )
                return "committed" if self._observe(self._deadline) == landed else "unconfirmed"
        except (OSError, RuntimeError, ValueError):
            pass
        return "unconfirmed" if effects_started else "refused"

    def _route_proof(self) -> _RouteProof | None:
        original = self._incumbent.route
        successor = self._candidate.endpoint
        left, right = _route_address(original), _route_address(successor)
        if left == right:
            return None
        if original.transport == "pipe":
            return left, right, None, None
        if os.name == "nt":
            return None
        old_inode, new_inode = (
            socket_identity(original.address),
            socket_identity(successor.address),
        )
        if old_inode is None or new_inode is None or old_inode == new_inode:
            return None
        return left, right, old_inode, new_inode

    def _transfer_and_read(self) -> _TransferVerdict:
        successor = self._candidate
        ready = Observation(self._incumbent.route, successor.peer, None, successor.selection)
        try:
            attempt_id = uuid.uuid4().hex
            transferred = self._owner.transfer_writer(attempt_id, self._deadline)
            actual = self._observe_transfer()
            if actual is None:
                return "unconfirmed"
            if transferred is not True or actual != ready:
                return "restore"
            read = self._owner.read_primary(successor, attempt_id, self._deadline)
            actual = self._observe_transfer()
            if actual is None:
                return "unconfirmed"
            verified = bool(
                type(read) is PrimaryRead
                and read.candidate == successor
                and read.attempt_id == attempt_id
                and read.complete_primary is True
                and read.noninteractive is True
                and actual == ready
            )
            self._deadline.remaining()
            return "ready" if verified else "restore"
        except (OSError, RuntimeError, ValueError):
            return "restore"

    def _observe_transfer(self) -> Observation | None:
        deadline = self._deadline
        deadline.remaining()
        observed = self._owner.observe(deadline)
        # A late contradiction denies recovery; no late evidence permits progress.
        if not self._can_restore(observed):
            return None
        deadline.remaining()
        return observed

    def _can_restore(self, observed: Observation) -> bool:
        original = self._incumbent
        paired = (
            observed.writer == original.writer
            and observed.admitted in (None, original.writer)
            or observed.writer in (self._candidate.peer, "vacant")
            and observed.admitted is None
        )
        return (
            observed.route == original.route
            and observed.selection == original.selection
            and paired
        )

    def _abort_transfer(self) -> Verdict:
        recovery = Deadline(_RECOVERY_SECONDS)
        if (
            self._can_restore(self._observe(recovery))
            and self._owner.restore_incumbent(recovery) is True
            and self._observe(recovery) == self._incumbent
        ):
            return "aborted"
        return "unconfirmed"

    def _observe(self, deadline: Deadline) -> Observation:
        deadline.remaining()
        record = self._owner.observe(deadline)
        deadline.remaining()
        return record
