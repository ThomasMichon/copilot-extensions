"""Private read-only preparation for a selected Vault peer not yet serving."""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from typing import Literal

from zdd.private_protocol import Deadline, PeerIdentity, read_frame, write_frame
from zdd.private_receiver import GuardedChannel

from . import config, serving_context
from .service_cooperative_readiness import _slot_evidence
from .service_handoff import peer_identity

_CONTRACT = "agent-vault.private-preparation"
_VERSION = 1


@dataclass(frozen=True)
class PreparationTarget:
    """Expected native identity and scope, captured by the owner outside the wire."""

    peer: PeerIdentity
    installation: str | None
    generation: str
    slot_identity: tuple[str, str]
    context: Literal["windows-interactive", "unix-user"]
    cache_scope: tuple[str, str]

    def offer(self, challenge: str) -> dict[str, object]:
        return {
            "contract": _CONTRACT,
            "version": _VERSION,
            "installation": self.installation,
            "generation": self.generation,
            "slot_identity": list(self.slot_identity),
            "context": self.context,
            "cache_scope": list(self.cache_scope),
            "challenge": challenge,
        }

    def _matches_local(self) -> bool:
        return (
            self.peer == peer_identity(os.getpid())
            and self.installation == config.installation_id()
            and (self.generation, self.slot_identity) == _slot_evidence()
        )


def respond(
    channel: GuardedChannel,
    owner: PeerIdentity,
    target: PreparationTarget,
    deadline: Deadline,
) -> bool:
    """Prove the existing scoped primary to this native owner, without serving."""
    try:
        channel.check_peer(deadline)
        if channel.peer != owner or not target._matches_local():
            return False
        offer = read_frame(channel, deadline)
        challenge = offer.get("challenge")
        if (
            not isinstance(challenge, str)
            or not re.fullmatch(r"[0-9a-f]{32}", challenge)
            or type(offer.get("version")) is not int
            or offer != target.offer(challenge)
        ):
            return False
        if (
            serving_context.verify_scoped_primary(
                expected_context=target.context,
                expected_scope=target.cache_scope,
            )
            != (target.context, target.cache_scope)
            or not target._matches_local()
        ):
            return False
        channel.check_peer(deadline)
        write_frame(channel, {**offer, "readable_primary": True}, deadline)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def prepare(channel: GuardedChannel, target: PreparationTarget, deadline: Deadline) -> bool:
    """Consume one capability proof from an exact, already pinned private peer."""
    try:
        channel.check_peer(deadline)
        if channel.peer != target.peer:
            return False
        offer = target.offer(uuid.uuid4().hex)
        write_frame(channel, offer, deadline)
        answer = read_frame(channel, deadline)
        channel.check_peer(deadline)
        return (
            type(answer.get("version")) is int
            and answer.get("readable_primary") is True
            and answer == {**offer, "readable_primary": True}
        )
    except (OSError, RuntimeError, ValueError):
        return False
