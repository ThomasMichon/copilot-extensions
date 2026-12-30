"""Explicit owner transition for an unresolved observation, never its settlement."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from typing import TYPE_CHECKING, Final, Literal, TypedDict
import uuid

from .snapshot_batch_state import SCOPE_FIELDS, STATE_FIELD, VERSION_FIELD, Document, _identity, _instant
from .watch_replay_types import json_object
from .watch_storage import _atomic_write_json

if TYPE_CHECKING:
    from .watch_replay_store import ReplayStore

RECOVERY_PROTOCOL = "agent-pull-requests.snapshot-query-recovery/v1"
ARCHIVE_GENERATIONS_PROTOCOL = "agent-pull-requests.snapshot-query-recovery-archives/v2"
MAX_RECOVERIES = 64
MAX_ARCHIVE_GENERATIONS = 64
RECOVERY_ARCHIVE_FILE = "snapshot-query-recoveries.json"
_ARCHIVE_PREFIX = "snapshot-query-recoveries."
_ARCHIVE_SUFFIX = ".json"
_ARCHIVE_GEN_RE = re.compile(r"^[1-9][0-9]*$")
_ARCHIVE_BYTES = 64 * 1024
_ARCHIVE_SCHEMA = "agent-pull-requests.snapshot-query-recovery-archive"
MIN_STALE_PENDING_COOLDOWN_SECONDS: Final = 60
MAX_STALE_PENDING_COOLDOWN_SECONDS: Final = 86_400
DEFAULT_STALE_PENDING_BACKOFF_SECONDS: Final = 60
_POLICY: Final = "retain-unknown"
_DISPOSITION: Final = "outcome-unknown"


def is_recovery_archive_filename(name: str) -> bool:
    """Return True for any reserved recovery archive filename (canonical or malformed)."""
    return name == RECOVERY_ARCHIVE_FILE or (
        name.startswith(_ARCHIVE_PREFIX) and name.endswith(_ARCHIVE_SUFFIX)
    )


def archive_path_for_generation(root: Path, generation: int) -> Path:
    """Return the canonical immutable path for archive generation ``generation >= 1``."""
    if type(generation) is not int or generation < 1:
        raise ValueError("archive generation must be a positive integer")
    if generation == 1:
        return root / RECOVERY_ARCHIVE_FILE
    return root / f"{_ARCHIVE_PREFIX}{generation}{_ARCHIVE_SUFFIX}"


def _parse_archive_generation(name: str) -> int:
    if name == RECOVERY_ARCHIVE_FILE:
        return 1
    if not (name.startswith(_ARCHIVE_PREFIX) and name.endswith(_ARCHIVE_SUFFIX)):
        raise ValueError("not a snapshot query recovery archive filename")
    middle = name[len(_ARCHIVE_PREFIX):-len(_ARCHIVE_SUFFIX)]
    if not _ARCHIVE_GEN_RE.fullmatch(middle):
        raise ValueError(f"invalid snapshot query recovery archive generation filename: {name}")
    gen = int(middle)
    if gen < 2:
        raise ValueError(f"invalid snapshot query recovery archive generation number: {name}")
    return gen


def validate_archived_generations(value: object) -> None:
    """Validate replay-committed multi-generation archive manifest (version 3)."""
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_ARCHIVE_GENERATIONS:
        raise ValueError("invalid bounded snapshot query recovery archive manifest")
    first_entry = value[0]
    if (
        not isinstance(first_entry, dict)
        or set(first_entry) != {"generation", "sha256"}
        or type(first_entry["generation"]) is not int
        or first_entry["generation"] < 1
    ):
        raise ValueError("invalid snapshot query recovery archive manifest entry")
    first_gen = first_entry["generation"]
    if first_gen == 1 and len(value) < 2:
        raise ValueError("invalid bounded snapshot query recovery archive manifest")
    for offset, entry in enumerate(value):
        if (
            not isinstance(entry, dict)
            or set(entry) != {"generation", "sha256"}
            or type(entry["generation"]) is not int
            or entry["generation"] != first_gen + offset
            or not _identity(entry["sha256"], 64)
        ):
            raise ValueError("invalid snapshot query recovery archive manifest entry")


def validate_stale_pending_cooldown(value: object) -> int | None:
    """Validate optional bounded cooldown seconds for stale pending fence recovery."""
    if value is None:
        return None
    if type(value) is not int or not (
        MIN_STALE_PENDING_COOLDOWN_SECONDS <= value <= MAX_STALE_PENDING_COOLDOWN_SECONDS
    ):
        raise ValueError(
            "stale_pending_cooldown_seconds must be an integer from "
            f"{MIN_STALE_PENDING_COOLDOWN_SECONDS} to {MAX_STALE_PENDING_COOLDOWN_SECONDS}"
        )
    return value


@dataclass(frozen=True)
class RecoverySelection:
    """Deliberate selection of an exact account/API fence and stable recovery ID."""

    key: str
    pending: str
    recovery_id: str
    policy: Literal["retain-unknown"]

    def __post_init__(self) -> None:
        _check_selection(self)


class RecoveryRecord(TypedDict):
    recovery_id: str
    key: str
    pending: str
    observed_at: float
    primary_until: float
    secondary_until: float
    recorded_at: float
    disposition: Literal["outcome-unknown"]


def _check_selection(selection: RecoverySelection) -> None:
    if (
        not isinstance(selection, RecoverySelection)
        or selection.policy != _POLICY
        or not _identity(selection.key, 64)
        or not _identity(selection.pending, 32)
        or not _identity(selection.recovery_id, 32)
    ):
        raise ValueError("explicit exact-fence snapshot query recovery selection required")


def validate_records(value: object, scopes: Mapping[str, Document]) -> None:
    """Validate bounded recovery facts against their continuing admission scopes."""
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_RECOVERIES:
        raise ValueError("invalid bounded snapshot query recovery history")
    identities: set[str] = set()
    fences: set[tuple[str, str]] = set()
    for row in value:
        if (
            not isinstance(row, dict)
            or set(row) != SCOPE_FIELDS | {"recovery_id", "recorded_at", "disposition"}
            or not _identity(row["key"], 64)
            or not _identity(row["pending"], 32)
            or not _identity(row["recovery_id"], 32)
            or row["disposition"] != _DISPOSITION
            or not all(_instant(row[field]) for field in (
                "observed_at", "recorded_at", "primary_until", "secondary_until",
            ))
        ):
            raise ValueError("invalid snapshot query recovery record")
        current = scopes.get(row["key"])
        fence = row["key"], row["pending"]
        if (
            current is None or row["recovery_id"] in identities or fence in fences
            or current["pending"] == row["pending"]
            or not row["observed_at"] <= row["recorded_at"] <= current["observed_at"]
            or any(current[field] < row[field] for field in ("primary_until", "secondary_until"))
        ):
            raise ValueError("snapshot query recovery history conflicts with admission")
        identities.add(row["recovery_id"])
        fences.add(fence)


def _check_store(store: ReplayStore, selection: RecoverySelection) -> None:
    _check_selection(selection)
    if not store.github_snapshot_batches:
        raise ValueError("selected snapshot batch owner and reader required")


def _read_single_archive(
    store: ReplayStore, state: Document, path: Path,
) -> tuple[list[RecoveryRecord], str]:
    import stat

    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("invalid snapshot query recovery archive path")
        with path.open("rb") as stream:
            data = stream.read(_ARCHIVE_BYTES + 1)
    except FileNotFoundError as exc:
        raise ValueError("snapshot query recovery archive missing or changed during read") from exc
    if len(data) > _ARCHIVE_BYTES:
        raise ValueError("snapshot query recovery archive exceeds its bound")
    value = json_object(data)
    if (
        set(value) != {"schema", "namespace", "recoveries"}
        or value["schema"] != _ARCHIVE_SCHEMA or value["namespace"] != store.namespace
    ):
        raise ValueError("snapshot query recovery archive owner mismatch")
    rows = value["recoveries"]
    validate_records(rows, {row["key"]: row for row in state["scopes"]})
    return list(rows), hashlib.sha256(data).hexdigest()


def _load_and_validate_archives(
    store: ReplayStore, document: Document,
) -> tuple[list[int], list[list[RecoveryRecord]], list[str], bool]:
    """Load and cross-validate all archive generations against the active replay ledger."""
    state = document[STATE_FIELD]
    version = document.get(VERSION_FIELD, 1)
    active_history: list[RecoveryRecord] = state.get("recoveries", [])

    discovered: dict[int, Path] = {}
    for entry in store.root.iterdir():
        if not is_recovery_archive_filename(entry.name):
            continue
        gen = _parse_archive_generation(entry.name)
        if gen in discovered:
            raise ValueError(f"duplicate snapshot query recovery archive generation: {gen}")
        discovered[gen] = entry

    if version == 3:
        committed = state["archived_generations"]
        min_gen = committed[0]["generation"]
        max_gen = committed[-1]["generation"]
        expected_gens = list(range(min_gen, max_gen + 1))
        window = {gen: path for gen, path in discovered.items() if gen >= min_gen}
        sorted_gens = sorted(window)
        if any(gen not in window for gen in expected_gens):
            raise ValueError("committed snapshot query recovery archive missing")
        if sorted_gens not in (expected_gens, [*expected_gens, max_gen + 1]):
            raise ValueError("unexpected snapshot query recovery archive generation")
    else:
        window = discovered
        sorted_gens = sorted(window)
        if sorted_gens != list(range(1, len(sorted_gens) + 1)):
            raise ValueError("snapshot query recovery archive generations are not contiguous")

    generations: list[list[RecoveryRecord]] = []
    digests: list[str] = []
    seen_ids: set[str] = set()
    seen_fences: set[tuple[str, str]] = set()
    for gen in sorted_gens:
        rows, digest = _read_single_archive(store, state, window[gen])
        for row in rows:
            fence = (row["key"], row["pending"])
            if row["recovery_id"] in seen_ids or fence in seen_fences:
                raise ValueError("duplicate snapshot query recovery across archive generations")
            seen_ids.add(row["recovery_id"])
            seen_fences.add(fence)
        generations.append(rows)
        digests.append(digest)

    if version == 3:
        committed = state["archived_generations"]
        expected = len(committed)
        for idx, entry in enumerate(committed):
            if digests[idx] != entry["sha256"]:
                raise ValueError("committed snapshot query recovery archive digest mismatch")
        # On v3 volumes, only an uncommitted extra generation (max_gen + 1) may
        # equal the full active ledger; overlap with a committed generation is invalid.
        retry_tail = bool(
            len(generations) == expected + 1
            and len(active_history) >= MAX_RECOVERIES
            and generations[-1] == active_history
        )
        if len(generations) == expected + 1 and not retry_tail:
            raise ValueError("uncommitted snapshot query recovery archive conflicts with active history")
    else:
        retry_tail = bool(
            generations
            and len(active_history) >= MAX_RECOVERIES
            and generations[-1] == active_history
        )
        if len(generations) > MAX_ARCHIVE_GENERATIONS and not retry_tail:
            raise ValueError("snapshot query recovery archive generation count exceeds limit")
        if len(generations) >= 2 and not (len(generations) == 2 and retry_tail):
            raise ValueError("snapshot query recovery archives exceed replay version")

    disjoint_archives = generations[:-1] if retry_tail else generations
    archived_ids = {row["recovery_id"] for gen in disjoint_archives for row in gen}
    archived_fences = {(row["key"], row["pending"]) for gen in disjoint_archives for row in gen}
    for row in active_history:
        if row["recovery_id"] in archived_ids or (row["key"], row["pending"]) in archived_fences:
            raise ValueError("snapshot query recovery active history overlaps archive")

    return sorted_gens, generations, digests, retry_tail


def _prune_superseded_archives(root: Path, *, min_generation: int) -> None:
    """Best-effort removal of archive files older than the committed sliding window."""
    if min_generation <= 1:
        return
    for entry in root.iterdir():
        if not is_recovery_archive_filename(entry.name):
            continue
        try:
            gen = _parse_archive_generation(entry.name)
        except ValueError:
            continue
        if gen < min_generation:
            try:
                entry.unlink()
            except OSError:
                pass


def _snapshot_batch_document(
    store: ReplayStore, *, expires_at: int, checkpoint: Callable[[], None] | None,
) -> Document:
    import copy

    def read_meta(document: Document) -> Document:
        return {
            VERSION_FIELD: document.get(VERSION_FIELD, 1),
            STATE_FIELD: copy.deepcopy(document[STATE_FIELD]),
        }

    return store._review_transaction(
        read_meta, expires_at=expires_at, checkpoint=checkpoint, persist=False,
    )


def _publish_archive_generation(
    store: ReplayStore,
    snap_state: Document,
    snap_history: list[RecoveryRecord],
    gen_numbers: list[int],
    digests: list[str],
    retry_tail: bool,
    *,
    before_replace: Callable[[], None],
    evict_oldest: bool = False,
) -> list[tuple[int, str]] | None:
    """Publish the next immutable archive generation outside the shared replay lock.

    Returns the retained ``(generation, sha256)`` window to commit in
    ``watch-replay.json``, or ``None`` if ``evict_oldest`` is ``False`` and
    ``MAX_ARCHIVE_GENERATIONS`` is already exhausted.
    """
    entries = list(zip(gen_numbers, digests))
    if retry_tail:
        if not evict_oldest and len(entries) > MAX_ARCHIVE_GENERATIONS:
            return None
        return entries[-MAX_ARCHIVE_GENERATIONS:] if evict_oldest else entries
    if not evict_oldest and len(entries) >= MAX_ARCHIVE_GENERATIONS:
        return None
    next_gen = (gen_numbers[-1] + 1) if gen_numbers else 1
    target = archive_path_for_generation(store.root, next_gen)
    # Persist the immutable generation before clearing the active ledger.
    # A crash before watch-replay replacement leaves both copies intact
    # for exact retry detection without clobbering prior generations.
    _atomic_write_json(
        target,
        {"schema": _ARCHIVE_SCHEMA, "namespace": store.namespace, "recoveries": snap_history},
        before_replace=before_replace, create_parent=False, no_clobber=True,
    )
    round_trip, new_digest = _read_single_archive(store, snap_state, target)
    if round_trip != snap_history:
        raise ValueError("snapshot query recovery archive did not round-trip")
    entries.append((next_gen, new_digest))
    return entries[-MAX_ARCHIVE_GENERATIONS:] if evict_oldest else entries


def _apply_archive_manifest(
    document: Document, state: Document, committed_entries: list[tuple[int, str]],
) -> None:
    if len(committed_entries) >= 2 or (
        len(committed_entries) == 1 and committed_entries[0][0] >= 2
    ):
        state["archived_generations"] = [
            {"generation": gen, "sha256": digest}
            for gen, digest in committed_entries
        ]
        document[VERSION_FIELD] = 3
    elif document.get(VERSION_FIELD, 1) < 2:
        document[VERSION_FIELD] = 2


def recover(
    store: ReplayStore, selection: RecoverySelection, *,
    lifecycle_checkpoint: Callable[[], None], expires_at: int,
    checkpoint: Callable[[], None] | None = None,
    archive_full_history: bool = False,
) -> RecoveryRecord:
    """Release only the selected fence under the embedding owner's joined lifecycle."""
    _check_store(store, selection)
    if not callable(lifecycle_checkpoint) or checkpoint is not None and not callable(checkpoint):
        raise ValueError("snapshot query recovery requires current lifecycle authority")
    if type(archive_full_history) is not bool:
        raise ValueError("snapshot query recovery archive selection must be explicit")
    recorded_at: float | None = None

    def current() -> None:
        lifecycle_checkpoint()
        if checkpoint is not None:
            checkpoint()
        store.check_current(expires_at, None)
        if recorded_at is not None and not recorded_at <= store.clock():
            raise ValueError("snapshot batch clock moved backwards")

    # 1. Snapshot replay metadata under a short read lock (no archive I/O under lock).
    snapshot = _snapshot_batch_document(store, expires_at=expires_at, checkpoint=current)
    snap_version = snapshot[VERSION_FIELD]
    snap_state = snapshot[STATE_FIELD]
    snap_history: list[RecoveryRecord] = list(snap_state.get("recoveries", []))

    # 2. Validate existing archives and (if needed) publish the next immutable generation
    # outside the shared replay lock.
    gen_numbers, generations, digests, retry_tail = _load_and_validate_archives(store, snapshot)
    all_archived = [row for gen in generations for row in gen]
    if any(row["recovery_id"] == selection.recovery_id for row in (*snap_history, *all_archived)):
        raise ValueError("recovery identity already recorded; use original readback")
    if any((row["key"], row["pending"]) == (selection.key, selection.pending) for row in all_archived):
        raise ValueError("snapshot query fence already archived")
    snap_row = next((r for r in snap_state["scopes"] if r["key"] == selection.key), None)
    if snap_row is None or snap_row["pending"] != selection.pending:
        raise ValueError("snapshot query fence differs from selected admission")

    committed_entries = list(zip(gen_numbers, digests))
    will_rotate = False
    if len(snap_history) >= MAX_RECOVERIES:
        if not archive_full_history:
            raise ValueError("snapshot query recovery capacity exhausted")
        will_rotate = True
        published = _publish_archive_generation(
            store, snap_state, snap_history, gen_numbers, digests, retry_tail,
            before_replace=current, evict_oldest=False,
        )
        if published is None:
            raise ValueError("snapshot query recovery archive capacity exhausted")
        committed_entries = published
    elif archive_full_history:
        raise ValueError("snapshot query recovery history is not full")

    # 3. Re-verify the replay snapshot and commit the bounded metadata update under a short lock.
    def transition(document: Document) -> RecoveryRecord:
        nonlocal recorded_at
        if document.get(VERSION_FIELD, 1) != snap_version or document[STATE_FIELD] != snap_state:
            raise ValueError("snapshot batch state changed during recovery")
        state = document[STATE_FIELD]
        row = next((r for r in state["scopes"] if r["key"] == selection.key), None)
        if row is None or row["pending"] != selection.pending:
            raise ValueError("snapshot query fence differs from selected admission")
        now = store.clock()
        if not _instant(now) or now < row["observed_at"]:
            raise ValueError("invalid or backwards snapshot batch clock")
        recorded_at = now
        result: RecoveryRecord = {
            "key": selection.key,
            "pending": selection.pending,
            "recovery_id": selection.recovery_id,
            "observed_at": row["observed_at"],
            "primary_until": row["primary_until"],
            "secondary_until": row["secondary_until"],
            "recorded_at": now,
            "disposition": _DISPOSITION,
        }
        history: list[RecoveryRecord] = [] if will_rotate else list(state.get("recoveries", []))
        history.append(result)
        state["recoveries"] = history
        _apply_archive_manifest(document, state, committed_entries)
        row.update(pending=None, observed_at=now)
        return result

    return store._review_transaction(
        transition, expires_at=expires_at, checkpoint=current, before_replace=current,
    )


def read_recovery(
    store: ReplayStore, selection: RecoverySelection, *, expires_at: int,
    checkpoint: Callable[[], None] | None = None,
) -> RecoveryRecord | None:
    """Read the exact original selection without touching current query admission."""
    _check_store(store, selection)
    # Snapshot replay metadata under a short read lock, then read and hash archives
    # outside the shared replay lock. Retry within a small bound only if replay
    # metadata actually rotated concurrently while reading archives.
    snapshot = _snapshot_batch_document(store, expires_at=expires_at, checkpoint=checkpoint)
    generations: list[list[RecoveryRecord]] = []
    for attempt in range(3):
        try:
            _gen_nums, generations, _digests, _retry_tail = _load_and_validate_archives(
                store, snapshot,
            )
            break
        except ValueError:
            if attempt == 2:
                raise
            latest = _snapshot_batch_document(store, expires_at=expires_at, checkpoint=checkpoint)
            if latest == snapshot:
                raise
            snapshot = latest
    store.check_current(expires_at, checkpoint)
    rows: list[RecoveryRecord] = snapshot[STATE_FIELD].get("recoveries", [])
    all_archived = [row for gen in generations for row in gen]
    found: RecoveryRecord | None = None
    for row in (*rows, *all_archived):
        if row["recovery_id"] == selection.recovery_id:
            if row["key"] != selection.key or row["pending"] != selection.pending:
                raise ValueError("snapshot query recovery readback selection differs")
            if found is not None and found != row:
                raise ValueError("snapshot query recovery archive conflicts with active history")
            found = row
    return found


def recovery_slots_remaining(state: Document) -> int:
    return max(0, MAX_RECOVERIES - len(state.get("recoveries", ())))


def recovery_capacity_withholds_admission(state: Document) -> bool:
    # At full capacity, preserve the existing ability to run one query when
    # nothing is pending; a stopped-owner archive requires an actual fence.
    limit = max(1, recovery_slots_remaining(state))
    scopes = state["scopes"]
    return len(scopes) >= limit and sum(row["pending"] is not None for row in scopes) >= limit


def stale_pending_eligible(
    document: Document, key: str, now: float, *, cooldown_seconds: int,
    allow_archive: bool = True,
) -> str | None:
    """Return the pending token if ``key`` is past cooldown and within recovery capacity."""
    state = document[STATE_FIELD]
    row = next((r for r in state["scopes"] if r["key"] == key), None)
    if row is None or row["pending"] is None:
        return None
    if not _instant(now) or now < row["observed_at"] or now < row["observed_at"] + cooldown_seconds:
        return None
    if not recovery_slots_remaining(state) and not allow_archive:
        return None
    return str(row["pending"])


def apply_stale_pending_recovery(
    document: Document,
    key: str,
    expected_pending: str,
    now: float,
    *,
    backoff_seconds: int = DEFAULT_STALE_PENDING_BACKOFF_SECONDS,
) -> RecoveryRecord | None:
    """Apply an in-place v2 ``outcome-unknown`` stale-pending transition on a locked document."""
    state = document[STATE_FIELD]
    history: list[RecoveryRecord] = state.get("recoveries", [])
    row = next((r for r in state["scopes"] if r["key"] == key), None)
    if row is None or row["pending"] != expected_pending:
        return None
    if not _instant(now) or now < row["observed_at"] or len(history) >= MAX_RECOVERIES:
        return None
    backoff_until = now + backoff_seconds
    if not _instant(backoff_until):
        raise ValueError("invalid snapshot batch recovery backoff instant")
    existing_ids = {r["recovery_id"] for r in history}
    recovery_id = uuid.uuid4().hex
    while recovery_id in existing_ids:
        recovery_id = uuid.uuid4().hex
    result: RecoveryRecord = {
        "key": key,
        "pending": expected_pending,
        "recovery_id": recovery_id,
        "observed_at": row["observed_at"],
        "primary_until": row["primary_until"],
        "secondary_until": row["secondary_until"],
        "recorded_at": now,
        "disposition": _DISPOSITION,
    }
    history.append(result)
    state["recoveries"] = history
    if document.get(VERSION_FIELD, 1) < 2:
        document[VERSION_FIELD] = 2
    row.update(
        pending=None,
        observed_at=now,
        secondary_until=max(row["secondary_until"], backoff_until),
    )
    return result


def recover_stale_pending(
    store: ReplayStore,
    key: str,
    *,
    cooldown_seconds: int,
    backoff_seconds: int = DEFAULT_STALE_PENDING_BACKOFF_SECONDS,
    expires_at: int,
    checkpoint: Callable[[], None] | None = None,
    archive_full_history: bool = True,
) -> RecoveryRecord | None:
    """Bounded cooldown-gated recovery of an unresolved pending fence for the active owner.

    Retains full ``outcome-unknown`` provenance in ``recoveries``. When the active
    ledger reaches ``MAX_RECOVERIES`` and ``archive_full_history`` is enabled, archives
    the full active ledger into the next immutable generation file outside the shared
    replay lock before recording the new receipt. Once ``MAX_ARCHIVE_GENERATIONS`` is
    reached, advances a sliding window of the latest ``MAX_ARCHIVE_GENERATIONS``
    committed generations and prunes superseded older archive files only after
    ``watch-replay.json`` commits, so observation never stalls on archive capacity.
    Never shortens existing backoff or refunds external request allowances, and
    applies an explicit ``secondary_until`` backoff window before re-probing.
    """
    import copy

    if not store.github_snapshot_batches:
        raise ValueError("selected snapshot batch owner and reader required")
    if not _identity(key, 64):
        raise ValueError("invalid snapshot batch scope identity")
    validate_stale_pending_cooldown(cooldown_seconds)
    if type(backoff_seconds) is not int or not (
        MIN_STALE_PENDING_COOLDOWN_SECONDS <= backoff_seconds <= MAX_STALE_PENDING_COOLDOWN_SECONDS
    ):
        raise ValueError(
            "backoff_seconds must be an integer from "
            f"{MIN_STALE_PENDING_COOLDOWN_SECONDS} to {MAX_STALE_PENDING_COOLDOWN_SECONDS}"
        )
    if checkpoint is not None and not callable(checkpoint):
        raise ValueError("snapshot query recovery checkpoint must be callable")
    if type(archive_full_history) is not bool:
        raise ValueError("snapshot query recovery archive selection must be explicit")

    def inspect_state(document: Document) -> tuple[str | None, Document | None]:
        stale = stale_pending_eligible(
            document, key, store.clock(), cooldown_seconds=cooldown_seconds,
            allow_archive=archive_full_history,
        )
        if stale is None:
            return None, None
        if len(document[STATE_FIELD].get("recoveries", [])) < MAX_RECOVERIES:
            return stale, None
        return stale, {
            VERSION_FIELD: document.get(VERSION_FIELD, 1),
            STATE_FIELD: copy.deepcopy(document[STATE_FIELD]),
        }

    stale_pending, full_snapshot = store._review_transaction(
        inspect_state, expires_at=expires_at, checkpoint=checkpoint, persist=False,
    )
    if stale_pending is None:
        return None

    recorded_at: float | None = None

    def current() -> None:
        if checkpoint is not None:
            checkpoint()
        store.check_current(expires_at, None)
        if recorded_at is not None and not recorded_at <= store.clock():
            raise ValueError("snapshot batch clock moved backwards")

    if full_snapshot is None:
        def transition(document: Document) -> RecoveryRecord | None:
            nonlocal recorded_at
            now = store.clock()
            if stale_pending_eligible(
                document, key, now, cooldown_seconds=cooldown_seconds, allow_archive=False,
            ) != stale_pending:
                return None
            recorded_at = now
            return apply_stale_pending_recovery(
                document, key, stale_pending, now, backoff_seconds=backoff_seconds,
            )

        return store._review_transaction(
            transition, expires_at=expires_at, checkpoint=current, before_replace=current,
        )

    snap_version = full_snapshot[VERSION_FIELD]
    snap_state = full_snapshot[STATE_FIELD]
    snap_history: list[RecoveryRecord] = list(snap_state.get("recoveries", []))

    gen_numbers, generations, digests, retry_tail = _load_and_validate_archives(
        store, full_snapshot,
    )
    all_archived = [row for gen in generations for row in gen]
    if any((row["key"], row["pending"]) == (key, stale_pending) for row in all_archived):
        raise ValueError("snapshot query fence already archived")
    committed_entries = _publish_archive_generation(
        store, snap_state, snap_history, gen_numbers, digests, retry_tail,
        before_replace=current, evict_oldest=True,
    )
    if committed_entries is None:
        return None
    used_ids = {row["recovery_id"] for row in (*snap_history, *all_archived)}

    def transition_archived(document: Document) -> RecoveryRecord | None:
        nonlocal recorded_at
        if document.get(VERSION_FIELD, 1) != snap_version or document[STATE_FIELD] != snap_state:
            return None
        now = store.clock()
        if stale_pending_eligible(
            document, key, now, cooldown_seconds=cooldown_seconds, allow_archive=True,
        ) != stale_pending:
            return None
        state = document[STATE_FIELD]
        row = next((r for r in state["scopes"] if r["key"] == key), None)
        if row is None or row["pending"] != stale_pending:
            return None
        backoff_until = now + backoff_seconds
        if not _instant(backoff_until):
            raise ValueError("invalid snapshot batch recovery backoff instant")
        recorded_at = now
        recovery_id = uuid.uuid4().hex
        while recovery_id in used_ids:
            recovery_id = uuid.uuid4().hex
        result: RecoveryRecord = {
            "key": key,
            "pending": stale_pending,
            "recovery_id": recovery_id,
            "observed_at": row["observed_at"],
            "primary_until": row["primary_until"],
            "secondary_until": row["secondary_until"],
            "recorded_at": now,
            "disposition": _DISPOSITION,
        }
        state["recoveries"] = [result]
        _apply_archive_manifest(document, state, committed_entries)
        row.update(
            pending=None,
            observed_at=now,
            secondary_until=max(row["secondary_until"], backoff_until),
        )
        return result

    committed = store._review_transaction(
        transition_archived, expires_at=expires_at, checkpoint=current, before_replace=current,
    )
    if committed is not None and committed_entries:
        _prune_superseded_archives(store.root, min_generation=committed_entries[0][0])
    return committed
