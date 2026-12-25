"""Current facts and corresponding events share ReplayStore's atomic transaction."""

from __future__ import annotations

import copy
import json
import uuid
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, TypeVar

from .repository_contract import (
    MAX_EVENTS, MAX_PENDING_RECONCILIATIONS, MAX_PULLS, RepositoryBackpressure, RepositoryIdentity,
    endpoint_matches, normalize_exclude_authors,
)
from .watch_contract import PRSnapshot
from .watch_replay import ObservationTarget

if TYPE_CHECKING:
    from .watch_replay_store import Commit, ReplayStore

_T = TypeVar("_T")
ObservationKey = tuple[str, str, int]

FACTS = (
    "provider", "pr_state", "merged", "head_sha", "base_ref", "base_sha", "mergeable",
    "checks_state", "checks_complete", "title", "draft", "author",
)


def validate_identity(
    snapshot: PRSnapshot, identity: RepositoryIdentity, number: int,
) -> dict[str, Any]:
    """Fence the selected backend before either replay or projection consumes evidence."""
    native = snapshot.native_snapshot
    if not isinstance(native, dict) or (
        native.get("provider"), native.get("repo"), native.get("pr"),
    ) != (identity.provider, identity.repo, number) or not endpoint_matches(
        identity.provider, native.get("api_base"), identity.endpoint,
    ):
        raise ValueError("snapshot differs from configured full repository identity")
    return native


def normalized(
    snapshot: PRSnapshot, identity: RepositoryIdentity, number: int, *, activity: bool = False,
) -> dict[str, Any]:
    """Keep bounded current facts without volatile timestamps or cursors."""
    native = validate_identity(snapshot, identity, number)
    facts = {name: copy.deepcopy(native.get(name)) for name in FACTS}
    facts["reviews"] = sorted([{
        name: review.get(name) for name in (
            "id", "state", "user", "commit_id", "dismissed",
            *(("submitted_at",) if activity else ()),
        )
    } for review in native.get("reviews", [])], key=lambda review: (
        str(review["id"]), str(review["user"]), str(review["commit_id"]),
    ))
    facts["check_failures"] = sorted([{
        name: failure.get(name) for name in ("name", "state", "source", "url")
    } for failure in native.get("check_failures", [])], key=lambda failure: (
        str(failure["name"]), str(failure["source"]), str(failure["url"]),
    ))
    facts["fingerprints"] = copy.deepcopy((native.get("observation") or {}).get("fingerprints"))
    if activity:
        facts.update(
            reviews_complete=native.get("reviews_complete"), updated_at=native.get("updated_at"),
        )
    from .repository_state import facts as validate_facts
    validate_facts(facts, activity=activity)
    return facts


def commit_ancestry(
    snapshot: PRSnapshot, identity: RepositoryIdentity, number: int,
) -> list[str] | None:
    """Return validated transient PR commit ancestry from a native snapshot, if present."""
    native = validate_identity(snapshot, identity, number)
    raw = native.get("commit_shas")
    if raw is None:
        return None
    from .repository_activity import validate_commit_shas
    return validate_commit_shas(raw)


def _target_history_floors(state: dict[str, Any]) -> dict[str, int]:
    floors: dict[str, int] = {}
    for row in state["repositories"]:
        floor = row["inventory"].get("history_floor")
        if type(floor) is int and floor > 0:
            floors[RepositoryIdentity.parse(row["identity"]).key] = floor
    return floors


def _active(
    state: dict[str, Any], now: int, *, history_floors: Mapping[str, int] | None = None,
) -> list[dict[str, Any]]:
    floors = _target_history_floors(state) if history_floors is None else history_floors
    return [row for row in state["registrations"] if (
        row["acknowledged"] >= floors.get(row["target"], 0)
        and (
            not row["cancelled"] and row["expires_at"] > now
            or row.get("delivered", row["acknowledged"]) > row["acknowledged"]
        )
    )]


def _registration_protects(
    row: dict[str, Any], event: dict[str, Any], now: int, *, history_floor: int = 0,
) -> bool:
    if row["target"] != event["target"] or row["acknowledged"] >= event["sequence"]:
        return False
    if history_floor and (
        event["sequence"] <= history_floor or row["acknowledged"] < history_floor
    ):
        return False
    if not (
        not row["cancelled"] and row["expires_at"] > now
        or event["sequence"] <= row.get("delivered", row["acknowledged"])
    ):
        return False
    req = row.get("request")
    raw_excluded = req.get("exclude_authors") if isinstance(req, dict) else None
    if isinstance(raw_excluded, list) and raw_excluded:
        from .repository_subscriptions import _event_excluded
        if _event_excluded(event, frozenset(raw_excluded)):
            return False
    return True


def _event(
    state: dict[str, Any], target: str, number: int | None, kind: str,
    facts: dict[str, Any] | None, now: int,
) -> str:
    if len(state["events"]) == MAX_EVENTS:
        floors = _target_history_floors(state)
        active = _active(state, now, history_floors=floors)
        first = state["events"][0]
        first_floor = floors.get(first["target"], 0)
        if not any(
            _registration_protects(row, first, now, history_floor=first_floor)
            for row in active
        ):
            state["events"].pop(0)
        else:
            obsolete_idx = next(
                (
                    idx for idx, ev in enumerate(state["events"])
                    if ev["sequence"] <= floors.get(ev["target"], 0)
                ),
                None,
            )
            if obsolete_idx is None:
                raise RepositoryBackpressure("repository event backpressure; unresolved delivery retained")
            state["events"].pop(obsolete_idx)
    event_id = uuid.uuid4().hex
    state["events"].append({
        "sequence": state["next_sequence"], "event_id": event_id,
        "target": target, "number": number, "kind": kind, "facts": copy.deepcopy(facts),
    })
    state["next_sequence"] += 1
    return event_id


def _trim_bytes(state: dict[str, Any], now: int, first_new: int, version: int) -> None:
    from .repository_state import encoded_sizes, sizes_fit
    total, payload = encoded_sizes(state)
    if sizes_fit(total, payload, version=version):
        return
    floors = _target_history_floors(state)
    active = _active(state, now, history_floors=floors)
    retained = list(state["events"])
    while not sizes_fit(total, payload, version=version):
        if not retained:
            raise RepositoryBackpressure("current facts exceed the reserved payload capacity")
        first = retained[0]
        first_floor = floors.get(first["target"], 0)
        first_protected = any(
            _registration_protects(row, first, now, history_floor=first_floor)
            for row in active
        )
        if not first_protected and first["sequence"] < first_new:
            evict_idx: int | None = 0
        else:
            evict_idx = next(
                (
                    idx for idx, ev in enumerate(retained)
                    if ev["sequence"] < first_new
                    and ev["sequence"] <= floors.get(ev["target"], 0)
                ),
                None,
            )
        if evict_idx is None:
            raise RepositoryBackpressure("unsettled or newly published events exceed capacity")
        victim = retained.pop(evict_idx)
        amount = len(json.dumps(victim, allow_nan=False).encode()) + (2 if retained else 0)
        total, payload = total - amount, payload - amount
    state["events"] = retained


def _active_review_numbers(document: dict[str, Any], identity: RepositoryIdentity) -> frozenset[int]:
    """Return PR numbers currently held by unsettled review operations on this repository."""
    held: set[int] = set()
    for row in document.get("reviews", ()):
        if not isinstance(row, dict):
            continue
        intent = row.get("intent")
        scope = intent.get("scope") if isinstance(intent, dict) else None
        if not isinstance(scope, dict):
            continue
        if (
            scope.get("provider") != identity.provider
            or not endpoint_matches(identity.provider, scope.get("endpoint"), identity.endpoint)
        ):
            continue
        actions = row.get("actions")
        if isinstance(actions, list) and any(
            not isinstance(action, dict) or action.get("state") != "confirmed"
            for action in actions
        ):
            number = scope.get("number")
            if type(number) is int and number >= 1:
                held.add(number)
    return frozenset(held)


def _is_terminal_facts(facts: object) -> bool:
    return isinstance(facts, dict) and (
        facts.get("merged") is True or facts.get("pr_state") == "closed"
    )


def _is_confirmed_terminal_pull(pull: Mapping[str, Any]) -> bool:
    return (
        pull.get("error") != "selection_reentry_unconfirmed"
        and _is_terminal_facts(pull.get("facts"))
    )


def _add_pending_reconciliation(row: dict[str, Any], number: int) -> None:
    _remove_overflow_entry(row, "deselected_reconciliations", number)
    _remove_overflow_entry(row, "terminal_reconciliations", number)
    pending = list(row.get("pending_reconciliations", ()))
    if number not in pending:
        if len(pending) >= MAX_PENDING_RECONCILIATIONS:
            raise RepositoryBackpressure("pending departure reconciliation capacity reached")
        pending.append(number)
        pending.sort()
        row["pending_reconciliations"] = pending


def _remove_pending_reconciliation(row: dict[str, Any], number: int) -> bool:
    pending = row.get("pending_reconciliations")
    if not isinstance(pending, list) or number not in pending:
        return False
    pending.remove(number)
    if not pending:
        row.pop("pending_reconciliations", None)
    return True


def _remove_overflow_entry(row: dict[str, Any], field: str, number: int) -> bool:
    entries = row.get(field)
    if not isinstance(entries, list):
        return False
    kept = [item for item in entries if item["number"] != number]
    if len(kept) == len(entries):
        return False
    if kept:
        row[field] = kept
    else:
        row.pop(field, None)
    return True


def _set_overflow_entry(row: dict[str, Any], field: str, item: dict[str, Any]) -> None:
    head_sha, base_sha = item["head_sha"], item["base_sha"]
    if len(head_sha) > 256 or (base_sha is not None and len(base_sha) > 256):
        return
    number = item["number"]
    _remove_pending_reconciliation(row, number)
    other = (
        "terminal_reconciliations"
        if field == "deselected_reconciliations"
        else "deselected_reconciliations"
    )
    _remove_overflow_entry(row, other, number)
    entries = [existing for existing in row.get(field, ()) if existing["number"] != number]
    if len(entries) >= MAX_PENDING_RECONCILIATIONS:
        oldest = min(entries, key=lambda entry: (entry["observed_at"], entry["number"]))
        entries.remove(oldest)
    entries.append(item)
    entries.sort(key=lambda entry: entry["number"])
    row[field] = entries


def _evict_departed_tombstone(
    row: dict[str, Any],
    known: dict[int, dict[str, Any]] | None = None,
    *,
    protected: frozenset[int] = frozenset(),
    allow_deselected_open: bool = False,
    prefer_pending_overflow: bool = False,
) -> bool:
    """Evict one departed pull to bound retained summaries.

    Active members, returning PRs in the current scan, and protected PRs
    (including unresolved departures on unfiltered repositories and PRs held by
    active review operations) are never evicted. On ``population_filter``
    targets (``allow_deselected_open=True``), already-reconciled deselected open
    non-members are evicted first (lossless), followed by confirmed terminal
    tombstones and finally pending departures whose numbers overflow into the
    bounded ``pending_reconciliations`` list so reconciliation and audit status
    are preserved without deadlocking new-member admission.
    """
    terminal_candidates = [
        (index, pull["departed_at"], pull["number"])
        for index, pull in enumerate(row["pulls"])
        if not pull["member"]
        and pull["number"] not in protected
        and pull["departed_at"] is not None
        and _is_confirmed_terminal_pull(pull)
    ]
    if allow_deselected_open:
        reconciled_open = [
            (index, pull["departed_at"], pull["number"])
            for index, pull in enumerate(row["pulls"])
            if not pull["member"]
            and pull["number"] not in protected
            and pull["departed_at"] is not None
            and not _is_confirmed_terminal_pull(pull)
            and pull.get("reconcile_pending") is not True
        ]
        pending_open = (
            [
                (index, pull["departed_at"], pull["number"])
                for index, pull in enumerate(row["pulls"])
                if not pull["member"]
                and pull["number"] not in protected
                and pull["departed_at"] is not None
                and pull.get("reconcile_pending") is True
            ]
            if len(row.get("pending_reconciliations", ())) < MAX_PENDING_RECONCILIATIONS
            else []
        )
        if prefer_pending_overflow:
            candidates = reconciled_open or pending_open or terminal_candidates
        else:
            candidates = reconciled_open or terminal_candidates or pending_open
    else:
        candidates = terminal_candidates
    if not candidates:
        return False
    index, _, number = min(candidates, key=lambda item: (item[1], item[2]))
    evicted = row["pulls"].pop(index)
    if known is not None:
        known.pop(number, None)
    if allow_deselected_open:
        if evicted.get("reconcile_pending") is True:
            _add_pending_reconciliation(row, number)
        elif (
            not _is_confirmed_terminal_pull(evicted)
            and isinstance(evicted.get("facts"), dict)
            and not evicted.get("error")
            and type(evicted.get("observed_at")) is int
            and evicted["observed_at"] > 0
        ):
            _set_overflow_entry(row, "deselected_reconciliations", {
                "number": number, "observed_at": evicted["observed_at"],
                "head_sha": evicted["facts"]["head_sha"], "base_sha": evicted["facts"]["base_sha"],
            })
    return True


def _new_repository(identity: RepositoryIdentity) -> dict[str, Any]:
    return {
        "identity": identity.document(), "pulls": [],
        "inventory": {"outcome": "unknown", "observed_at": None, "last_complete_at": None,
                      "error": "", "pages": 0},
    }


def _validate_filter_revision(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 128
        or any(ord(ch) < 32 for ch in value)
    ):
        raise ValueError("invalid filtered inventory revision")
    return value


def _try_event(
    state: dict[str, Any], target: str, number: int | None, kind: str,
    facts: dict[str, Any] | None, now: int,
) -> bool:
    """Append an event when ring capacity allows; return False under protected backpressure."""
    try:
        _event(state, target, number, kind, facts, now)
        return True
    except RepositoryBackpressure:
        return False


def _mark_history_gap(state: dict[str, Any], row: dict[str, Any]) -> None:
    """Advance sequence past all existing subscriptions so they rebaseline via query."""
    gap_seq = state["next_sequence"]
    state["next_sequence"] = gap_seq + 1
    row["inventory"]["history_floor"] = gap_seq


def _invalidate_filter_revision(
    state: dict[str, Any], row: dict[str, Any], key: str, expected_revision: str, now: int,
) -> bool:
    """Invalidate stale complete coverage and member claims after a filter_revision change.

    State invalidation must never be blocked by a full, subscription-protected event ring.
    If any invalidation event cannot be appended, advance ``history_floor`` so affected
    subscribers receive ``repository_history_gap`` and rebaseline from fresh query state.
    """
    inv = row["inventory"]
    if inv.get("filter_revision") == expected_revision:
        return False
    has_prior_state = (
        inv.get("outcome") != "unknown"
        or inv.get("last_complete_at") is not None
        or inv.get("filter_revision") is not None
        or any(pull["member"] for pull in row["pulls"])
    )
    if not has_prior_state:
        return False
    prior_outcome, prior_error = inv["outcome"], inv["error"]
    prior_floor = inv.get("history_floor")
    row["inventory"] = {
        "outcome": "unavailable",
        "observed_at": now,
        "last_complete_at": None,
        "error": "filter_revision_changed",
        "pages": 0,
        "filter_revision": expected_revision,
    }
    if prior_floor is not None:
        row["inventory"]["history_floor"] = prior_floor
    dropped = False
    if (prior_outcome, prior_error) != ("unavailable", "filter_revision_changed"):
        if not _try_event(state, key, None, "coverage", {
            "outcome": "unavailable", "error": "filter_revision_changed",
        }, now):
            dropped = True
    for pull in row["pulls"]:
        if pull["member"]:
            pull.update(member=False, departed_at=now)
            if _is_confirmed_terminal_pull(pull):
                pull.pop("reconcile_pending", None)
            else:
                pull["reconcile_pending"] = True
            if not _try_event(state, key, pull["number"], "departure", pull["facts"], now):
                dropped = True
    if dropped:
        _mark_history_gap(state, row)
    return True


class RepositoryProjection:
    """One selected namespace's current-state/event view over ReplayStore custody."""

    def __init__(
        self,
        store: ReplayStore,
        identities: Iterable[RepositoryIdentity],
        *,
        filtered_inventory_keys: Iterable[str] = (),
        filtered_inventory_revisions: Mapping[str, str] | None = None,
    ) -> None:
        self.store = store
        self.identities = {identity.key: identity for identity in identities}
        revs = {
            key: _validate_filter_revision(rev)
            for key, rev in (filtered_inventory_revisions or {}).items()
        }
        self._filtered_inventory_revisions: dict[str, str] = revs
        self._filtered_inventory_keys: frozenset[str] = frozenset(filtered_inventory_keys) | frozenset(revs)
        if not store.repository_cache or any(
            identity.namespace != store.namespace for identity in self.identities.values()
        ):
            raise ValueError("repository projection requires its selected namespace owner")

    def reconcile_filter_revisions(
        self, *, expires_at: int, checkpoint: Callable[[], None] | None = None,
    ) -> bool:
        """Invalidate persisted coverage whenever a configured population_filter revision changed."""
        if not self._filtered_inventory_revisions:
            return False

        def reconcile(document: dict[str, Any], commit: Callable[[], None]) -> bool:
            state = document["repository_cache"]
            now = int(self.store.clock())
            first_new = state["next_sequence"]
            invalidated_rows: list[dict[str, Any]] = []
            for key, expected_rev in self._filtered_inventory_revisions.items():
                if key not in self.identities:
                    continue
                row = next((
                    r for r in state["repositories"]
                    if RepositoryIdentity.parse(r["identity"]).key == key
                ), None)
                if row is not None and _invalidate_filter_revision(state, row, key, expected_rev, now):
                    invalidated_rows.append(row)
            if invalidated_rows:
                version = 2 if self.store.repository_continuing else 1
                try:
                    _trim_bytes(state, now, first_new, version)
                except RepositoryBackpressure:
                    # Drop newly emitted invalidation events if a protected ring is at byte capacity,
                    # persist invalidated state, and mark history_floor so subscribers rebaseline.
                    state["events"] = [
                        ev for ev in state["events"] if ev["sequence"] < first_new
                    ]
                    state["next_sequence"] = first_new
                    for inv_row in invalidated_rows:
                        _mark_history_gap(state, inv_row)
                    _trim_bytes(state, now, state["next_sequence"], version)
                commit()
            return bool(invalidated_rows)

        return self.store._review_transaction(
            reconcile, expires_at=expires_at, checkpoint=checkpoint, persist=False, staged=True,
        )

    def _transaction(
        self, operation: Callable[[dict[str, Any]], _T], *, expires_at: int,
        checkpoint: Callable[[], None] | None = None, persist: bool = False,
    ) -> _T:
        def selected(document: dict[str, Any]) -> _T:
            return operation(document["repository_cache"])
        return self.store._review_transaction(
            selected, expires_at=expires_at, checkpoint=checkpoint, persist=persist,
        )

    def plans(
        self, inventories: dict[str, dict[str, Any]], **authority: Any,
    ) -> dict[ObservationKey, ObservationTarget]:
        """Plan members and unresolved departures without acquiring forge evidence."""
        def plan(document: dict[str, Any]) -> dict[ObservationKey, ObservationTarget]:
            state = document["repository_cache"]
            targets: dict[ObservationKey, ObservationTarget] = {}
            for key, identity in self.identities.items():
                previous = next((row for row in state["repositories"]
                                 if RepositoryIdentity.parse(row["identity"]).key == key), None)
                scan_numbers = set(inventories[key]["numbers"])
                reconcile_numbers: set[int] = set()
                if previous is not None:
                    if key in self._filtered_inventory_keys:
                        held = _active_review_numbers(document, identity)
                        for pull in previous["pulls"]:
                            if pull["member"] or pull["number"] in held:
                                scan_numbers.add(pull["number"])
                            elif pull.get("reconcile_pending") is True:
                                reconcile_numbers.add(pull["number"])
                        reconcile_numbers.update(previous.get("pending_reconciliations", ()))
                        reconcile_numbers -= scan_numbers
                    else:
                        scan_numbers.update(pull["number"] for pull in previous["pulls"] if (
                            pull["member"] or self.unresolved_departure(key, pull)
                        ))
                planned_numbers = sorted(scan_numbers)[:MAX_PULLS * 2] + sorted(reconcile_numbers)
                for number in sorted(planned_numbers):
                    targets[(key, identity.repo, number)] = ObservationTarget(
                        key, identity.repo, number, frozenset(),
                    )
            return targets
        return self.store._review_transaction(plan, persist=False, **authority)

    def unresolved_departure(self, key: str, pull: dict[str, Any]) -> bool:
        if key in self._filtered_inventory_keys:
            return pull.get("reconcile_pending") is True
        facts = pull["facts"]
        return (
            facts is None or pull.get("error") == "selection_reentry_unconfirmed"
            or facts["pr_state"] == "open" and not facts["merged"]
        )

    def members(self, **authority: Any) -> frozenset[ObservationKey]:
        """Read effective membership, retaining members across incomplete scans."""
        def selected(state: dict[str, Any]) -> frozenset[ObservationKey]:
            result: set[ObservationKey] = set()
            for row in state["repositories"]:
                identity = RepositoryIdentity.parse(row["identity"])
                if identity.key in self.identities:
                    result.update(
                        (identity.key, identity.repo, pull["number"])
                        for pull in row["pulls"] if pull["member"]
                    )
            return frozenset(result)
        return self._transaction(selected, **authority)

    def cached_keys(self, **authority: Any) -> frozenset[ObservationKey]:
        """Read all currently retained pull keys in cache (including terminal rows)."""
        def selected(state: dict[str, Any]) -> frozenset[ObservationKey]:
            result: set[ObservationKey] = set()
            for row in state["repositories"]:
                identity = RepositoryIdentity.parse(row["identity"])
                if identity.key in self.identities:
                    result.update(
                        (identity.key, identity.repo, pull["number"])
                        for pull in row["pulls"]
                    )
                    result.update(
                        (identity.key, identity.repo, num)
                        for num in row.get("pending_reconciliations", ())
                    )
                    for field in ("deselected_reconciliations", "terminal_reconciliations"):
                        result.update(
                            (identity.key, identity.repo, item["number"])
                            for item in row.get(field, ())
                        )
            return frozenset(result)
        return self._transaction(selected, **authority)

    def unobserved_keys(self, **authority: Any) -> frozenset[ObservationKey]:
        """Membership placeholders are not hydrated cache entries."""
        def selected(state: dict[str, Any]) -> frozenset[ObservationKey]:
            return frozenset(
                (identity.key, identity.repo, pull["number"])
                for row in state["repositories"]
                if (identity := RepositoryIdentity.parse(row["identity"])).key in self.identities
                for pull in row["pulls"] if pull["facts"] is None
            )
        return self._transaction(selected, **authority)

    def reconcile_pending_keys(self, **authority: Any) -> frozenset[ObservationKey]:
        """Read pull keys that still require post-scan departure reconciliation."""
        def selected(state: dict[str, Any]) -> frozenset[ObservationKey]:
            result: set[ObservationKey] = set()
            for row in state["repositories"]:
                identity = RepositoryIdentity.parse(row["identity"])
                if identity.key in self.identities:
                    result.update(
                        (identity.key, identity.repo, pull["number"])
                        for pull in row["pulls"]
                        if pull.get("reconcile_pending") is True
                    )
                    result.update(
                        (identity.key, identity.repo, num)
                        for num in row.get("pending_reconciliations", ())
                    )
            return frozenset(result)
        return self._transaction(selected, **authority)

    def apply(
        self, inventories: dict[str, dict[str, Any]],
        snapshots: dict[ObservationKey, PRSnapshot | None], **authority: Any,
    ) -> dict[str, Any]:
        """Commit current facts and their durable events in one owner replacement."""
        prepared: dict[ObservationKey, dict[str, Any] | None] = {}
        ancestry: dict[ObservationKey, list[str] | None] = {}
        for key, snapshot in snapshots.items():
            try:
                prepared[key] = normalized(
                    snapshot, self.identities[key[0]], key[2],
                    activity=self.store.repository_activity,
                ) if (
                    snapshot is not None
                ) else None
                if snapshot is not None and self.store.repository_activity:
                    commits = commit_ancestry(snapshot, self.identities[key[0]], key[2])
                    if commits is not None:
                        ancestry[key] = commits
            except (ValueError, TypeError):
                prepared[key] = None
                ancestry.pop(key, None)
        if ancestry:
            return self.apply_facts(inventories, prepared, commit_ancestry=ancestry, **authority)
        return self.apply_facts(inventories, prepared, **authority)

    def apply_facts(
        self, inventories: dict[str, dict[str, Any]],
        snapshots: dict[ObservationKey, dict[str, Any] | None], *,
        observed_at: int | None = None,
        commit_ancestry: dict[ObservationKey, list[str] | None] | None = None,
        **authority: Any,
    ) -> dict[str, Any]:
        """Publish facts/events atomically; omitted inventories retain coverage."""
        from .repository_state import facts as validate_facts
        observed_at = int(self.store.clock()) if observed_at is None else observed_at
        if type(observed_at) is not int or not 0 <= observed_at <= self.store.clock():
            raise ValueError("invalid observation cycle timestamp")
        def apply(document: dict[str, Any], commit: Commit) -> dict[str, Any]:
            state = document["repository_cache"]
            now = int(self.store.clock())
            first_new = state["next_sequence"]
            changed = False
            for key, identity in self.identities.items():
                row = next((row for row in state["repositories"]
                            if RepositoryIdentity.parse(row["identity"]).key == key), None)
                scan = inventories.get(key)
                if row is None:
                    if scan is None:
                        continue
                    row = _new_repository(identity)
                    state["repositories"].append(row)
                initial = row["inventory"]["last_complete_at"] is None and not row["pulls"]
                if scan is not None:
                    changed = True
                    pending = frozenset(
                        num
                        for (snap_key, _repo, num), snap in snapshots.items()
                        if snap_key == key and snap is not None
                    )
                    allow_deselected_open = key in self._filtered_inventory_keys
                    held_reviews = (
                        _active_review_numbers(document, identity)
                        if allow_deselected_open else frozenset()
                    )
                    self._apply_inventory(
                        state, row, key, scan, observed_at, now, initial,
                        protected=pending | held_reviews,
                        allow_deselected_open=allow_deselected_open,
                    )
                known = {pull["number"]: pull for pull in row["pulls"]}
                for number, pull in known.items():
                    selected = (key, identity.repo, number)
                    if selected not in snapshots:
                        continue
                    facts = copy.deepcopy(snapshots[selected])
                    try:
                        if facts is not None:
                            validate_facts(facts, activity=self.store.repository_activity)
                            if facts["provider"] != identity.provider:
                                raise ValueError("normalized provider binding mismatch")
                    except (ValueError, TypeError):
                        facts = None
                    if facts is None:
                        if pull.get("error") not in {"selection_reentry_unconfirmed", "snapshot_unavailable"}:
                            pull["error"] = "snapshot_unavailable"
                            changed = True
                        continue
                    changed = True
                    previous = pull["facts"]
                    event_id = None
                    if previous != facts or self.store.repository_activity and pull["activity"] is None:
                        kind = "baseline" if previous is None else (
                            "terminal" if facts["pr_state"] == "closed" or facts["merged"] else "change"
                        )
                        event_id = _event(state, key, number, kind, facts, now)
                    if self.store.repository_activity:
                        from .repository_activity import advance, validate_commit_shas
                        raw_commits = (
                            commit_ancestry.get(selected)
                            if commit_ancestry is not None else None
                        )
                        valid_commits = (
                            validate_commit_shas(raw_commits) if raw_commits is not None else None
                        )
                        initial_facts: dict[str, Any] | None = None
                        if valid_commits is not None and pull["activity"] is not None:
                            cand_id = pull["activity"]["candidate"]["event_id"]
                            cand_event = next(
                                (ev for ev in state["events"] if ev["event_id"] == cand_id),
                                None,
                            )
                            if cand_event is not None and isinstance(cand_event.get("facts"), dict):
                                initial_facts = cand_event["facts"]
                        pull["activity"] = advance(
                            previous, facts, pull["activity"], event_id, observed_at,
                            commit_shas=valid_commits, initial_candidate_facts=initial_facts,
                        )
                    pull.update(facts=facts, observed_at=observed_at, error="")
                    if scan is None:
                        pull.pop("reconcile_pending", None)
                pending_numbers = list(row.get("pending_reconciliations", ())) if scan is None else []
                deselected_numbers = (
                    [item["number"] for item in row.get("deselected_reconciliations", ())]
                    if scan is None else []
                )
                terminal_by_num = (
                    {item["number"]: item for item in row.get("terminal_reconciliations", ())}
                    if scan is None else {}
                )
                overflow_numbers = pending_numbers + [
                    num for num in (*deselected_numbers, *terminal_by_num)
                    if num not in pending_numbers
                ]
                pending_set = frozenset(pending_numbers)
                if overflow_numbers:
                    pending_protected = (
                        frozenset(
                            num
                            for (snap_key, _repo, num), snap in snapshots.items()
                            if snap_key == key and snap is not None
                        )
                        | _active_review_numbers(document, identity)
                    )
                    allow_deselected = key in self._filtered_inventory_keys
                for number in overflow_numbers:
                    selected = (key, identity.repo, number)
                    if selected not in snapshots:
                        continue
                    facts = copy.deepcopy(snapshots[selected])
                    try:
                        if facts is not None:
                            validate_facts(facts, activity=self.store.repository_activity)
                            if facts["provider"] != identity.provider:
                                raise ValueError("normalized provider binding mismatch")
                    except (ValueError, TypeError):
                        facts = None
                    if facts is None:
                        if number not in pending_set:
                            term_item = terminal_by_num.get(number)
                            if term_item is not None and term_item.get("merged") is True:
                                continue
                            changed = True
                            _remove_overflow_entry(row, "deselected_reconciliations", number)
                            _remove_overflow_entry(row, "terminal_reconciliations", number)
                            if (
                                len(row.get("pending_reconciliations", ()))
                                < MAX_PENDING_RECONCILIATIONS
                            ):
                                _add_pending_reconciliation(row, number)
                        continue
                    changed = True
                    if _is_terminal_facts(facts):
                        _remove_pending_reconciliation(row, number)
                        _remove_overflow_entry(row, "deselected_reconciliations", number)
                        _remove_overflow_entry(row, "terminal_reconciliations", number)
                        event_id = _event(state, key, number, "terminal", facts, now)
                        if len(row["pulls"]) >= MAX_PULLS * 2 and not _evict_departed_tombstone(
                            row, known,
                            protected=pending_protected,
                            allow_deselected_open=allow_deselected,
                            prefer_pending_overflow=True,
                        ):
                            _set_overflow_entry(row, "terminal_reconciliations", {
                                "number": number, "observed_at": observed_at,
                                "pr_state": facts["pr_state"], "merged": facts["merged"],
                                "head_sha": facts["head_sha"], "base_sha": facts["base_sha"],
                            })
                            continue
                        restored: dict[str, Any] = {
                            "number": number, "member": False, "departed_at": observed_at,
                            "observed_at": observed_at, "error": "", "facts": facts,
                        }
                        if self.store.repository_activity:
                            from .repository_activity import advance, validate_commit_shas
                            raw_commits = (
                                commit_ancestry.get(selected)
                                if commit_ancestry is not None else None
                            )
                            valid_commits = (
                                validate_commit_shas(raw_commits)
                                if raw_commits is not None else None
                            )
                            restored["activity"] = advance(
                                None, facts, None, event_id, observed_at,
                                commit_shas=valid_commits, initial_candidate_facts=None,
                            )
                        row["pulls"].append(restored)
                        known[number] = restored
                    else:
                        _set_overflow_entry(row, "deselected_reconciliations", {
                            "number": number, "observed_at": observed_at,
                            "head_sha": facts["head_sha"], "base_sha": facts["base_sha"],
                        })
            if changed:
                _trim_bytes(state, now, first_new, 2 if self.store.repository_continuing else 1)
                commit()
            return {"status": "projected", "cursor": state["next_sequence"] - 1}
        return self.store._review_transaction(apply, persist=False, staged=True, **authority)

    def _apply_inventory(
        self, state: dict[str, Any], row: dict[str, Any], key: str, scan: dict[str, Any],
        observed_at: int, now: int, initial: bool, *, protected: frozenset[int] = frozenset(),
        allow_deselected_open: bool = False,
    ) -> None:
        expected_rev = self._filtered_inventory_revisions.get(key)
        scan_rev_raw = scan.get("filter_revision")
        active_rev: str | None = None
        if expected_rev is not None:
            if scan_rev_raw is not None and _validate_filter_revision(scan_rev_raw) != expected_rev:
                raise ValueError("inventory filter_revision differs from configured population_filter")
            active_rev = expected_rev
        elif scan_rev_raw is not None and allow_deselected_open:
            active_rev = _validate_filter_revision(scan_rev_raw)
        if active_rev is not None:
            _invalidate_filter_revision(state, row, key, active_rev, now)
        coverage: dict[str, Any] = {
            "outcome": scan["outcome"], "observed_at": observed_at, "pages": scan["pages"],
            "error": scan["error"], "last_complete_at": (
                observed_at if scan["outcome"] == "complete" else row["inventory"]["last_complete_at"]
            ),
        }
        if active_rev is not None:
            coverage["filter_revision"] = active_rev
        prior_floor = row["inventory"].get("history_floor")
        if prior_floor is not None:
            coverage["history_floor"] = prior_floor
        if (coverage["outcome"], coverage["error"]) != (
            row["inventory"]["outcome"], row["inventory"]["error"],
        ):
            _event(state, key, None, "coverage", {
                "outcome": coverage["outcome"], "error": coverage["error"],
            }, now)
        row["inventory"] = coverage
        known = {pull["number"]: pull for pull in row["pulls"]}
        incoming_numbers = frozenset(scan["numbers"])
        incoming = incoming_numbers | protected
        # Mark confirmed complete-scan departures BEFORE admitting new rows so
        # newly deselected open non-members on population_filter targets can be
        # evicted cleanly when the retention ring is already at capacity.
        if scan["outcome"] == "complete":
            for number, pull in known.items():
                if number not in incoming_numbers and pull["member"]:
                    pull.update(member=False, departed_at=now)
                    if allow_deselected_open and not _is_confirmed_terminal_pull(pull):
                        pull["reconcile_pending"] = True
                    _event(state, key, number, "departure", pull["facts"], now)
        for number in scan["numbers"]:
            if number in known and not known[number]["member"]:
                known[number].update(
                    member=True, departed_at=None, error="selection_reentry_unconfirmed",
                )
                known[number].pop("reconcile_pending", None)
                _event(state, key, number, "entry", None, now)
        for number in scan["numbers"]:
            if number not in known:
                if (
                    len(row["pulls"]) >= MAX_PULLS * 2
                    and not _evict_departed_tombstone(
                        row, known, protected=incoming,
                        allow_deselected_open=allow_deselected_open,
                    )
                ):
                    raise RepositoryBackpressure("retained repository summary capacity reached")
                _remove_pending_reconciliation(row, number)
                _remove_overflow_entry(row, "deselected_reconciliations", number)
                _remove_overflow_entry(row, "terminal_reconciliations", number)
                new_pull: dict[str, Any] = {
                    "number": number, "member": True, "departed_at": None,
                    "observed_at": None, "error": "", "facts": None,
                }
                if self.store.repository_activity:
                    new_pull["activity"] = None
                row["pulls"].append(new_pull)
                known[number] = new_pull
                _event(state, key, number, "baseline" if initial else "entry", None, now)

    def query(
        self, key: str, *, after: int = 0, limit: int = 16, number: int | None = None,
        exclude_authors: list[str] | None = None, **authority: Any,
    ) -> dict[str, Any]:
        """Read a bounded current-state page without triggering provider acquisition."""
        if key not in self.identities or type(after) is not int or after < 0 or (
            type(limit) is not int or not 1 <= limit <= 16
        ) or number is not None and (type(number) is not int or number < 1):
            raise ValueError("invalid bounded repository query")
        excluded = normalize_exclude_authors(exclude_authors, self.identities[key].provider)
        def query(state: dict[str, Any]) -> dict[str, Any]:
            from .repository_subscriptions import _page
            return _page(
                state, self.identities[key], after, limit, number, int(self.store.clock()),
                exclude_authors=excluded,
            )
        return self._transaction(query, **authority)

    def emit_stale_reminder(
        self, key: str, number: int, event_facts: dict[str, Any], **authority: Any,
    ) -> dict[str, Any]:
        """Atomically append one durable ``stale_reminder_due`` event, deduplicated by review+milestone."""
        if not self.store.repository_stale_reminders:
            raise ValueError("stale_reminder_due events require selected stale-reminders storage")
        if key not in self.identities or type(number) is not int or number < 1:
            raise ValueError("invalid stale-reminder event target")
        from .repository_stale_reminders import validate_event_facts
        validate_event_facts(event_facts)
        milestone = event_facts["milestone"]
        waiting_review_id = event_facts["waiting_review_id"]

        def emit(state: dict[str, Any]) -> dict[str, Any]:
            now = int(self.store.clock())
            for existing in state["events"]:
                if (
                    existing["kind"] == "stale_reminder_due"
                    and existing["target"] == key
                    and existing["number"] == number
                    and isinstance(existing.get("facts"), dict)
                    and existing["facts"].get("waiting_review_id") == waiting_review_id
                    and existing["facts"].get("milestone") == milestone
                ):
                    return {
                        "status": "already_emitted",
                        "event_id": existing["event_id"],
                        "sequence": existing["sequence"],
                    }
            if not any(
                RepositoryIdentity.parse(row["identity"]).key == key
                for row in state["repositories"]
            ):
                state["repositories"].append(_new_repository(self.identities[key]))
            first_new = state["next_sequence"]
            event_id = _event(state, key, number, "stale_reminder_due", event_facts, now)
            _trim_bytes(state, now, first_new, 2 if self.store.repository_continuing else 1)
            return {
                "status": "emitted",
                "event_id": event_id,
                "sequence": state["next_sequence"] - 1,
            }

        return self._transaction(emit, persist=True, **authority)
