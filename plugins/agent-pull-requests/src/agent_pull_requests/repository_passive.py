"""Display-only reads and coverage over the selected repository projection."""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from .filtered_state import Checkpoint, Document
from .repository_contract import RepositoryIdentity
from .repository_subscriptions import _integer, _page
from .snapshot_batch_recovery import recovery_capacity_withholds_admission, recovery_slots_remaining
from .snapshot_batch_state import STATE_FIELD, recovery_owns_cooldown, scope

if TYPE_CHECKING:
    from .repository_projection import RepositoryProjection

PROTOCOL = "agent-pull-requests.display-query/v1"
_RECOVERY_CAPACITY = "snapshot_recovery_capacity"
_REASONS = {
    "local-admission-deferred": "local_admission",
    "native-admission-pending": "unsettled_native_admission",
    "native-admission-recovery-capacity": _RECOVERY_CAPACITY,
    "native-admission-recovery-cooldown": "native_recovery_cooldown",
    "owner-prelaunch-refused": "local_admission",
    "no-query-launched": "pre_send_unclassified",
    "credential-unavailable": "credential_failure",
    "transport-unavailable": "transport_failure",
    "credential-or-transport-unavailable": "credential_or_transport",
    "invalid-provider-evidence": "invalid_data",
    "provider_retry_after_cooldown": "provider_throttle",
    "provider-throttled": "provider_throttle",
    "provider_read_backoff_cooldown": "local_read_backoff",
    "qualification_unavailable": "qualification_unavailable",
    "operation-budget-exhausted": "operation_budget",
    "page-limit": "inventory_bound",
    "page_limit": "inventory_bound",
    "pull-limit": "inventory_bound",
    "pull_limit": "inventory_bound",
}


class PassiveRepositoryView:
    def __init__(
        self, projection: RepositoryProjection, *, interval: float, batch_keys: frozenset[str],
    ) -> None:
        self.projection = projection
        self.generation = uuid.uuid4().hex
        self.fresh_seconds = math.ceil(2 * interval)
        self._batch_keys = batch_keys
        self._retry: dict[str, tuple[int, str, int]] = {}
        self._success: dict[str, int] = {}

    def record_inventory(self, inventories: Mapping[str, Document], observed_at: int) -> None:
        retry: dict[str, tuple[int, str, int]] = {}
        for key, scan in inventories.items():
            if scan["outcome"] in ("partial", "complete") and scan["pages"]:
                self._success[key] = max(observed_at, self._success.get(key, observed_at))
            reason = scan.get("error")
            backoff = scan.get("backoff")
            until = (
                backoff.get("not_before") if isinstance(backoff, dict)
                else scan.get("next_eligible_at")
            )
            if (
                isinstance(reason, str) and isinstance(until, (int, float))
                and not isinstance(until, bool) and observed_at < until <= 2**53 - 1
            ):
                retry[key] = (observed_at, reason, math.ceil(until))
        self._retry = retry

    def _fresh(self, instant: int | None, now: int) -> bool:
        return instant is not None and 0 <= now - instant <= self.fresh_seconds

    def _coverage(
        self, identity: RepositoryIdentity, row: Document | None, now: int, batches: dict[str, Document],
        recoveries: Sequence[Document], recovery_capacity: tuple[int, bool] | None,
    ) -> Document:
        inventory = row["inventory"] if row is not None else {}
        outcome = inventory.get("outcome", "unknown")
        observed_at = inventory.get("observed_at")
        watermark = inventory.get("last_complete_at")
        reason = inventory.get("error", "")
        members = [pull for pull in row["pulls"] if pull["member"]] if row is not None else []
        observed = [
            pull["observed_at"] for pull in members
            if pull["facts"] is not None and pull["observed_at"] is not None
        ]
        if watermark is not None:
            observed.append(watermark)
        pending: set[int] = set()
        if row is not None:
            pending.update(
                pull["number"] for pull in row["pulls"] if (
                    (pull["facts"] is None or pull["error"] or not self._fresh(pull["observed_at"], now))
                    if pull["member"] else self.projection.unresolved_departure(identity.key, pull)
                )
            )
            pending.update(row.get("pending_reconciliations", ()))
        retry = self._retry.get(identity.key)
        next_time = retry[2] if (
            retry is not None and retry[:2] == (observed_at, reason) and retry[2] > now
        ) else None
        limit = _REASONS.get(reason, "unclassified") if reason else None
        selected = identity.key in self._batch_keys
        admission = batches.get(scope(identity)) if selected else None
        slots, withheld = recovery_capacity if selected and recovery_capacity is not None else (None, False)
        if slots is not None and limit == _RECOVERY_CAPACITY:
            limit, next_time = None, None
        if admission is not None:
            provider_resume = math.ceil(max(admission["primary_until"], admission["secondary_until"]))
            if admission["pending"] is not None:
                limit, next_time = "unsettled_native_admission", None
            elif provider_resume > now and (next_time is None or next_time <= provider_resume):
                recovered = recovery_owns_cooldown(admission, recoveries)
                limit = "native_recovery_cooldown" if recovered else "provider_throttle"
                next_time = provider_resume
        if (admission is not None and admission["pending"] is not None and slots == 0) or (
            withheld and (admission is None or admission["pending"] is None)
        ):
            limit, next_time = _RECOVERY_CAPACITY, None
        complete = outcome == "complete" and self._fresh(observed_at, now) and not pending
        last_success = max(
            (stamp for stamp in (
                watermark, self._success.get(identity.key),
                observed_at if outcome in ("partial", "complete") and inventory["pages"] else None,
            ) if stamp is not None),
            default=None,
        )
        return {
            "provider": identity.provider, "repo": identity.repo, "repository_key": identity.key,
            "last_success": last_success,
            "watermark": watermark, "complete": complete,
            "outcome": "complete" if complete else (
                "partial" if outcome in ("complete", "partial") else outcome
            ),
            "oldest_age_seconds": max(0, now - min(observed)) if observed else None,
            "backlog": len(pending) if row is not None and (pending or watermark is not None) else None,
            "limiting_reason": limit or (
                "not_observed" if outcome == "unknown" else (
                    "refresh_backlog" if pending else "inventory_stale" if not complete else None
                )
            ),
            "next_eligible_at": next_time,
            **({"snapshot_recovery_slots_remaining": slots} if slots is not None else {}),
        }

    def _recovery_capacity(self, state: Document) -> tuple[int, bool] | None:
        if self.projection.store.stale_pending_cooldown_seconds is None or not state:
            return None
        return recovery_slots_remaining(state), recovery_capacity_withholds_admission(state)

    def coverage(self, *, expires_at: int, checkpoint: Checkpoint | None) -> list[Document]:
        def summarize(document: Document) -> list[Document]:
            now = int(self.projection.store.clock())
            state = document["repository_cache"]
            batch_state = document.get(STATE_FIELD, {})
            batches = {row["key"]: row for row in batch_state.get("scopes", ())}
            recoveries = batch_state.get("recoveries", ())
            capacity = self._recovery_capacity(batch_state)
            rows = {RepositoryIdentity.parse(row["identity"]).key: row for row in state["repositories"]}
            return [self._coverage(identity, rows.get(key), now, batches, recoveries, capacity)
                    for key, identity in self.projection.identities.items()]

        return self.projection.store._review_transaction(
            summarize, expires_at=expires_at, checkpoint=checkpoint, persist=False,
        )

    def query(
        self, key: str, payload: Document, *, expires_at: int, checkpoint: Checkpoint | None,
    ) -> Document:
        if payload.keys() - {"after", "limit", "number"}:
            raise ValueError("invalid display query fields")
        after = _integer(payload.get("after", 0))
        limit = _integer(payload.get("limit", 16), 1, 16)
        number = _integer(payload["number"], 1) if "number" in payload else None
        identity = self.projection.identities[key]

        def read(document: Document) -> Document:
            now = int(self.projection.store.clock())
            state = document["repository_cache"]
            batch_state = document.get(STATE_FIELD, {})
            batches = {row["key"]: row for row in batch_state.get("scopes", ())}
            row = next((entry for entry in state["repositories"]
                        if RepositoryIdentity.parse(entry["identity"]).key == key), None)
            coverage = self._coverage(
                identity, row, now, batches, batch_state.get("recoveries", ()),
                self._recovery_capacity(batch_state),
            )
            page = _page(state, identity, after, limit, number, now)
            retained = [pull for pull in page["pulls"] if pull["facts"] is not None]
            complete = coverage["complete"] and not page["more"] and (
                bool(retained) if number is not None else True
            )
            observed = [pull["observed_at"] for pull in retained if pull["observed_at"] is not None]
            if complete and coverage["watermark"] is not None:
                observed.append(coverage["watermark"])
            instant = min(observed) if observed else None
            return {
                "facts": retained if retained or complete else None,
                "observed_at": instant,
                "freshness": "unknown" if instant is None else (
                    "fresh" if self._fresh(instant, now) and coverage["complete"]
                    and not any(pull["error"] for pull in retained) else "stale"
                ),
                "complete": complete and not any(
                    pull["error"] or not self._fresh(pull["observed_at"], now) for pull in retained
                ),
                "generation": self.generation,
                "retry_at": coverage["next_eligible_at"],
                "more": page["more"],
                "next_after": page["pulls"][-1]["number"] if page["more"] and page["pulls"] else None,
            }

        return self.projection.store._review_transaction(
            read, expires_at=expires_at, checkpoint=checkpoint, persist=False,
        )
