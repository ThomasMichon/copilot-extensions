"""Bounded, generation-tracked single-PR refresh hints for serialized observation."""

from __future__ import annotations

import threading
from collections.abc import Collection, Mapping
from typing import Any

REFRESH_HINT_PROTOCOL = "agent-pull-requests.refresh-hint/v1"
MAX_PENDING_REFRESH_HINTS = 128
MAX_INT32 = 2_147_483_647

HintKey = tuple[str, int]
TargetKey = tuple[str, str, int]


class RefreshHintQueueFull(ValueError):
    """Pending refresh-hint queue is at its bounded capacity."""


def validate_refresh_hint_number(value: object) -> int:
    """Accept only a positive 32-bit integer PR number (reject booleans)."""
    if type(value) is not int or not 1 <= value <= MAX_INT32:
        raise ValueError("invalid refresh hint PR number")
    return value


class RefreshHintQueue:
    """Thread-safe FIFO refresh-hint queue with mid-read successor retention.

    Hints never fabricate repository membership or spawn parallel forge reads.
    They prioritize reads inside the owning ``ReplayObserver`` cycle while
    preserving at least half of each cycle's budget for periodic work.
    """

    def __init__(self, *, max_pending: int = MAX_PENDING_REFRESH_HINTS) -> None:
        if type(max_pending) is not int or max_pending < 1:
            raise ValueError("max_pending must be a positive integer")
        self.max_pending = max_pending
        self._lock = threading.Lock()
        self._pending: dict[HintKey, int] = {}
        self._generation = 0

    def enqueue(self, repository_key: str, number: int) -> dict[str, Any]:
        """Enqueue or coalesce a hint; reject overflow above ``max_pending``."""
        pr_number = validate_refresh_hint_number(number)
        if not isinstance(repository_key, str) or not repository_key:
            raise ValueError("invalid refresh hint repository_key")
        entry: HintKey = (repository_key, pr_number)
        with self._lock:
            coalesced = entry in self._pending
            if not coalesced and len(self._pending) >= self.max_pending:
                raise RefreshHintQueueFull("refresh_hint_queue_full")
            self._generation += 1
            self._pending[entry] = self._generation
            pending = len(self._pending)
        return {
            "accepted": True,
            "coalesced": coalesced,
            "number": pr_number,
            "pending": pending,
        }

    def snapshot(self) -> dict[HintKey, int]:
        """Capture an ordered point-in-time snapshot of pending hint generations."""
        with self._lock:
            return dict(self._pending)

    def has_pending(self) -> bool:
        with self._lock:
            return bool(self._pending)

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def complete(self, repository_key: str, number: int, expected_generation: int) -> bool:
        """Clear a hint if unchanged; if superseded mid-read, move successor to tail."""
        entry: HintKey = (repository_key, number)
        with self._lock:
            current = self._pending.get(entry)
            if current is None:
                return False
            if current == expected_generation:
                del self._pending[entry]
                return True
            # Move mid-read successor to the tail so repeated hints cannot starve later PRs.
            del self._pending[entry]
            self._pending[entry] = current
            return False

    def defer_to_tail(self, repository_key: str, number: int) -> None:
        """Rotate a failed hint to the tail while preserving its generation."""
        entry: HintKey = (repository_key, number)
        with self._lock:
            current = self._pending.get(entry)
            if current is not None:
                del self._pending[entry]
                self._pending[entry] = current

    def prune_unknown(
        self,
        pre_inventory_snapshot: Mapping[HintKey, int],
        *,
        complete_repo_keys: Collection[str],
        known_pairs: Collection[HintKey],
    ) -> int:
        """Drop pre-inventory hints whose PR is absent after a complete inventory scan."""
        pruned = 0
        with self._lock:
            for entry, pre_gen in pre_inventory_snapshot.items():
                repo_key, _number = entry
                if repo_key not in complete_repo_keys or entry in known_pairs:
                    continue
                if self._pending.get(entry) == pre_gen:
                    del self._pending[entry]
                    pruned += 1
        return pruned

    def select_targets(
        self,
        available_keys: Collection[TargetKey],
        *,
        periodic_runnable_count: int,
        max_total: int,
    ) -> tuple[list[TargetKey], dict[HintKey, int], bool]:
        """Pick FIFO hinted targets while reserving up to half of ``max_total`` for runnable periodic work."""
        by_pair: dict[HintKey, TargetKey] = {
            (key[0], key[2]): key for key in available_keys
        }
        with self._lock:
            ordered = list(self._pending.items())
        eligible: list[tuple[TargetKey, HintKey, int]] = []
        eligible_set: set[TargetKey] = set()
        for pair, gen in ordered:
            target_key = by_pair.get(pair)
            if target_key is not None and target_key not in eligible_set:
                eligible.append((target_key, pair, gen))
                eligible_set.add(target_key)
        reserved_periodic = min(max(0, periodic_runnable_count), max_total - (max_total // 2))
        hint_budget = max(0, max_total - reserved_periodic)
        selected_keys = [key for key, _pair, _gen in eligible[:hint_budget]]
        claimed = {pair: gen for _key, pair, gen in eligible}
        has_overflow = len(eligible) > len(selected_keys)
        return selected_keys, claimed, has_overflow
