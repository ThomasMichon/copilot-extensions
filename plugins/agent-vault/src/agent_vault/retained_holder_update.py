"""Default-off client selection against an already qualified Vault holder."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

CONTRACT = "agent-vault.retained-holder"
VERSION = 1


@dataclass(frozen=True)
class HolderProof:
    """Evidence from the same native peer used for the cache-only read."""

    incarnation: str
    installation: str
    policy_epoch: int
    contract: str
    versions: frozenset[int]
    context_verified: bool
    primary_readable: bool

    def qualified(self) -> bool:
        return (
            bool(self.incarnation)
            and bool(self.installation)
            and type(self.policy_epoch) is int
            and self.policy_epoch >= 0
            and self.contract == CONTRACT
            and all(type(version) is int and version > 0 for version in self.versions)
            and VERSION in self.versions
            and self.context_verified is True
            and self.primary_readable is True
        )


@dataclass(frozen=True)
class Selection:
    slot: str
    revision: int
    holder: HolderProof


@dataclass(frozen=True)
class CandidateRead:
    slot: str
    holder: HolderProof
    version: int
    approved_primary_read: bool


class ClientSelection(Protocol):
    def current(self) -> Selection | None: ...

    def compare_and_publish(self, expected: Selection, candidate_slot: str) -> bool:
        """Atomically compare selection and holder evidence, then publish only the client."""
        ...


class UpdateOutcome(Enum):
    DISABLED = "disabled"
    HOLDER_UNQUALIFIED = "holder-unqualified"
    SELECTION_CHANGED = "selection-changed"
    CANDIDATE_UNCONFIRMED = "candidate-unconfirmed"
    PUBLICATION_UNCONFIRMED = "publication-unconfirmed"
    PUBLISHED = "published"


def publish_compatible_client(
    *,
    expected: Selection,
    candidate_slot: str,
    selection: ClientSelection,
    read_candidate: Callable[[str, HolderProof, int], CandidateRead | None],
    enabled: bool = False,
) -> UpdateOutcome:
    """Qualify the completed candidate through its pinned cache-only consumer."""
    if enabled is not True:
        return UpdateOutcome.DISABLED
    try:
        current = selection.current()
    except Exception:
        return UpdateOutcome.HOLDER_UNQUALIFIED
    if current is None or not current.holder.qualified():
        return UpdateOutcome.HOLDER_UNQUALIFIED
    if current != expected:
        return UpdateOutcome.SELECTION_CHANGED
    if not candidate_slot or candidate_slot == current.slot:
        return UpdateOutcome.CANDIDATE_UNCONFIRMED
    try:
        read = read_candidate(candidate_slot, current.holder, VERSION)
    except Exception:
        return UpdateOutcome.CANDIDATE_UNCONFIRMED
    if (
        read is None
        or read.slot != candidate_slot
        or read.holder != current.holder
        or type(read.version) is not int
        or read.version != VERSION
        or read.approved_primary_read is not True
    ):
        return UpdateOutcome.CANDIDATE_UNCONFIRMED
    try:
        applied = selection.compare_and_publish(current, candidate_slot)
    except Exception:
        return UpdateOutcome.PUBLICATION_UNCONFIRMED
    if applied is True:
        return UpdateOutcome.PUBLISHED
    if applied is False:
        return UpdateOutcome.SELECTION_CHANGED
    return UpdateOutcome.PUBLICATION_UNCONFIRMED
