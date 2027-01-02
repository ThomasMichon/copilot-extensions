"""Cooperative Vault staging and commit for an explicit native transition owner."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import ContextManager, Literal, Protocol

from zdd.private_protocol import Deadline, PeerIdentity, read_frame, write_frame
from zdd.private_receiver import GuardedChannel

from . import serving_context
from .rendezvous import Endpoint, is_local_native_endpoint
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

    def __post_init__(self) -> None:
        if (
            self.endpoint.pid != self.peer.pid
            or not self.generation
            or not self.selection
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
    }


def attest_candidate(
    channel: GuardedChannel,
    deadline: Deadline,
    *,
    expected_owner: PeerIdentity,
    candidate: Candidate,
) -> bool:
    """Reply on a private, already owner-bound channel without opening work admission."""
    channel.check_peer(deadline)
    if channel.peer != expected_owner or peer_identity(os.getpid()) != candidate.peer:
        return False
    offer = read_frame(channel, deadline)
    if type(offer.get("version")) is not int or offer != _offer(candidate):
        return False
    try:
        context = serving_context.verify()
    except serving_context.ServingContextError:
        return False
    if (
        context.get("state") != "verified"
        or context.get("context") != candidate.context
        or context.get("primary_at_start") not in {"readable", "empty"}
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


class TransferOwner(Protocol):
    """Native owner callbacks; never loaded from a wire frame.

    Transfer drains and fences admission, then places the existing writer
    lease in the exact incoming process while both remain non-admitting.
    Publication switches the exact route before enabling incoming admission.
    Restore must settle any incoming lease before reopening the incumbent.
    """

    def fence(self, deadline: Deadline) -> ContextManager[None]: ...
    def observe(self) -> Observation: ...
    def transfer_writer(self, deadline: Deadline) -> bool: ...
    def publish(self, deadline: Deadline) -> bool: ...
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

    def commit(self, channel: GuardedChannel, *, consented: bool) -> Verdict:
        if self._state != "staged":
            return "refused"
        self._state = "spent"
        if consented is not True:
            return "refused"
        successor = self._candidate
        effects_started = False
        try:
            with self._owner.fence(self._deadline):
                if (
                    self._owner.observe() != self._incumbent
                    or not verify_candidate(channel, successor, self._deadline)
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
                observed = self._owner.observe()
                if transferred is not True or observed != ready:
                    if (
                        observed.route == self._incumbent.route
                        and observed.selection == self._incumbent.selection
                        and observed.writer in {self._incumbent.writer, successor.peer}
                        and observed.admitted in {None, self._incumbent.writer}
                        and self._owner.restore_incumbent(self._deadline) is True
                        and self._owner.observe() == self._incumbent
                    ):
                        return "aborted"
                    return "unconfirmed"
                self._deadline.remaining()
                if self._owner.publish(self._deadline) is not True:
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
