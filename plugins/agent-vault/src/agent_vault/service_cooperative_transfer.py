"""Cooperative Vault staging and commit for an explicit native transition owner."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import ContextManager, Literal, Protocol

from zdd.private_protocol import Deadline, PeerIdentity, read_frame, write_frame
from zdd.private_receiver import GuardedChannel

from . import cache_recovery, serving_context
from .cache import get_cache
from .rendezvous import Endpoint, is_local_native_endpoint
from .service_cooperative_readiness import _slot_evidence
from .service_handoff import peer_identity

_CONTRACT = "agent-vault.cooperative-prepare"
_VERSION = 1
Verdict = Literal["committed", "aborted", "refused", "unconfirmed"]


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


def _cache_scope() -> tuple[str, str]:
    cache = get_cache()
    with cache._selection_guard():
        cache._refresh_selection()
        return cache_recovery.source_key(cache._root_dir), cache_recovery.source_key(
            cache._base_dir
        )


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
    if type(offer.get("version")) is not int or offer != _offer(candidate):
        return False

    def matches() -> bool:
        return (
            observe_endpoint() == candidate.endpoint
            and observe_selection() == candidate.selection
            and _slot_evidence() == (candidate.generation, candidate.slot_identity)
            and _cache_scope() == candidate.cache_scope
        )

    try:
        if not matches():
            return False
        context = serving_context.verify()
        if not matches():
            return False
    except (OSError, RuntimeError, ValueError):
        return False
    if (
        context.get("state") != "verified"
        or context.get("context") != candidate.context
        or context.get("primary_at_start") != "readable"
    ):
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
    offer = _offer(candidate)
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
    """Positive owner observations under the native selector/publication fence."""

    route: Endpoint
    writer: PeerIdentity
    admitted: PeerIdentity | None
    selection: str


@dataclass(frozen=True)
class PrimaryRead:
    """Verified consumer receipt after writer acquisition, not the preparation reply."""

    candidate: Candidate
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
    def observe(self) -> Observation: ...
    def authorize(
        self,
        incumbent: Observation,
        successor: Candidate,
        deadline: Deadline,
    ) -> bool:
        """Check fresh consent for this exact pair under the native fence."""
        ...

    def transfer_writer(self, deadline: Deadline) -> bool: ...
    def read_primary(self, candidate: Candidate, deadline: Deadline) -> PrimaryRead | None:
        """Verify approved required primary reads on the acquired writer without prompting."""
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
            incumbent.admitted != incumbent.writer
            or incumbent.route.pid != incumbent.writer.pid
            or incumbent.selection != candidate.selection
            or incumbent.writer.pid == candidate.peer.pid
            or incumbent.writer.principal != candidate.peer.principal
            or incumbent.route.installation_id != candidate.endpoint.installation_id
            or incumbent.route.transport != candidate.endpoint.transport
            or incumbent.route.address == candidate.endpoint.address
        ):
            raise ValueError("Vault transaction requires distinct bound peers and one incumbent")
        self._incumbent = incumbent
        self._candidate = candidate
        self._owner = owner
        self._deadline = deadline
        self._state: Literal["new", "staged", "spent"] = "new"

    def stage(self, channel: GuardedChannel | None) -> bool:
        """A missing/legacy/refusing peer never reaches any owner effect."""
        if self._state != "new":
            return False
        self._state = "spent"
        if channel is None:
            return False
        try:
            if self._owner.observe() != self._incumbent:
                return False
            if not verify_candidate(channel, self._candidate, self._deadline):
                return False
            if self._owner.observe() != self._incumbent:
                return False
        except (OSError, RuntimeError, ValueError):
            return False
        self._state = "staged"
        return True

    def abort(self) -> None:
        self._state = "spent"

    def commit(self, channel: GuardedChannel) -> Verdict:
        if self._state != "staged":
            return "refused"
        self._state = "spent"
        successor = self._candidate
        effects_started = False
        try:
            with self._owner.fence(self._deadline):
                if (
                    self._owner.observe() != self._incumbent
                    or not verify_candidate(channel, successor, self._deadline)
                    or self._owner.observe() != self._incumbent
                    or self._owner.authorize(self._incumbent, successor, self._deadline)
                    is not True
                    or self._owner.observe() != self._incumbent
                ):
                    return "refused"
                self._deadline.remaining()
                effects_started = True
                transferred = self._owner.transfer_writer(self._deadline)
                ready = Observation(
                    self._incumbent.route,
                    successor.peer,
                    None,
                    successor.selection,
                )
                if transferred is not True or self._owner.observe() != ready:
                    return self._abort_transfer()
                read = self._owner.read_primary(successor, self._deadline)
                if (
                    type(read) is not PrimaryRead
                    or read.candidate != successor
                    or read.complete_primary is not True
                    or read.noninteractive is not True
                    or self._owner.observe() != ready
                ):
                    return self._abort_transfer()
                self._deadline.remaining()
                if self._owner.publish_route(self._deadline) is not True:
                    return "unconfirmed"
                published = Observation(
                    successor.endpoint,
                    successor.peer,
                    None,
                    successor.selection,
                )
                if self._owner.observe() != published:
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
                return "committed" if self._owner.observe() == landed else "unconfirmed"
        except (OSError, RuntimeError, ValueError):
            return "unconfirmed" if effects_started else "refused"

    def _abort_transfer(self) -> Verdict:
        observed = self._owner.observe()
        original = self._incumbent
        paired = (
            observed.writer == original.writer
            and observed.admitted in (None, original.writer)
            or observed.writer == self._candidate.peer
            and observed.admitted is None
        )
        if (
            observed.route == original.route
            and observed.selection == original.selection
            and paired
            and self._owner.restore_incumbent(self._deadline) is True
            and self._owner.observe() == original
        ):
            return "aborted"
        return "unconfirmed"
