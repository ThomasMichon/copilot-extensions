"""Carry a trusted owner's exact continuity observation over the native channel."""

from __future__ import annotations

from zdd.native_activation import NativeActivation, NativeContinuity
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, Refusal, read_frame, write_frame
from zdd.private_unix import UnixChannel
from zdd.routing import Endpoint


def _query(old: Endpoint, new: Endpoint) -> dict[str, object]:
    return {"operation": "observe-native-writer", "old": old.to_dict(), "candidate": new.to_dict()}


def observe_owner(
    channel: UnixChannel, deadline: Deadline, old: Endpoint, new: Endpoint, timeout: float,
) -> NativeContinuity:
    observation = Deadline(min(timeout, deadline.remaining()))
    request = _query(old, new)
    write_frame(channel, request, observation)
    report = read_frame(channel, observation)
    writer = report.pop("writer", None)
    if report != request or not isinstance(writer, dict) or set(writer) != {"pid", "birth", "principal"}:
        raise PrivateIPCError(Refusal.AUTHORITY)
    pid, birth, principal = writer["pid"], writer["birth"], writer["principal"]
    if type(pid) is not int or not isinstance(birth, str) or not isinstance(principal, str):
        raise PrivateIPCError(Refusal.IDENTITY)
    return NativeContinuity(old, new, (PeerIdentity(pid, birth, principal),), True)


def answer_owner_observation(
    channel: UnixChannel, deadline: Deadline, activation: NativeActivation, candidate: Endpoint, *, writer: Endpoint,
) -> None:
    old = activation.prepared.predecessor
    observation = Deadline(min(activation.timeout, deadline.remaining()))
    request = _query(old, candidate)
    if read_frame(channel, observation) != request:
        raise PrivateIPCError(Refusal.PROTOCOL)
    observed = activation.observe(old, candidate, observation.remaining())
    if (
        type(observed) is not NativeContinuity or observed.predecessor != old or observed.successor != candidate
        or observed.preserved is not True or type(observed.writers) is not tuple or len(observed.writers) != 1
        or type(observed.writers[0]) is not PeerIdentity
        or (observed.writers[0].pid, observed.writers[0].start_time) != (writer.pid, writer.process_start_time)
    ):
        raise PrivateIPCError(Refusal.AUTHORITY)
    peer = observed.writers[0]
    deadline.remaining()
    write_frame(
        channel, {**request, "writer": {"pid": peer.pid, "birth": peer.start_time, "principal": peer.principal}},
        observation,
    )
