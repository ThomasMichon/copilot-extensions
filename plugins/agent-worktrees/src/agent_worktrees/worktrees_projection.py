"""Bounded current rows published by the resident Worktrees authority.

This storage seam does not assemble facts, load tracking records or enroll
producers. Live reads use only complete publications by this process. Durable
reads are explicitly advisory, including after restart.
"""

from __future__ import annotations

import copy
import json
import math
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, closing, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import app_footprint, worktrees_observation_contract as observations
from .worktrees_projection_index import (
    INDEX_SCHEMA,
    IndexDiff,
    ProjectionError,
    ProjectionOwnershipChanged,
    ProjectionUnavailable,
    Selection,
    SelectionIndex,
    durable_selection,
)

SCHEMA_VERSION = 1
NAMING_FREE_STORAGE_VERSION = 2
MAX_ROW_BYTES = 64 * 1024
MAX_TEXT_BYTES = 4096
MAX_COLLECTION_ITEMS = 128
MAX_DEPTH = 6
ROW_FIELDS = frozenset("""
id branch path repo machine platform machine_identity_version environment execution_machine
status started_at title resume_count
last_resumed_at codename creation_nonce session_count last_session_id head_session_id head_yielded execution_leg
turn_state last_activity_at undelivered_inbox_depth turn_state_source
execution_leg_live completed_at kind owner interface origin checkout_managed checkout_present
picker_hidden agent_bound bound_agent dispatch_attempt active_effort charter follow_up paused startup_policy recovery_candidate startup_pending_auth
sparse_mode sparse_paths
summary status_note_at activity activity_at caller_worktree controller_revision
controllers controller_findings reciprocal_relation owner_ref pair_id pair_role
pair_kind current_profile_assignment state ahead behind dirty current_branch
branch_drift cleanup_bucket closure ff_eligible mux_session mux_clients
mux_attached turn_count session_head_mismatch session_head_mismatch_scanned_id
live_session_ids session_lock_live session_lock_stale stale_lock_pids
live_intent live_intent_at live_intent_idle live_rest live_rest_at message_activity pr pr_count
caller_state delegate_finalizable delegate_finalizable_reason
claims_summary claims_links claims_assets claims_link_count claims_links_complete claims_projection
session_bare_orphan session_bound_live
session_bridge_live fact_provenance mux_last_known
mux_observation_unavailable session_lock_observation_unavailable hydration
""".split())
_BOOL_FIELDS = frozenset("""
execution_leg_live checkout_managed checkout_present picker_hidden agent_bound follow_up paused recovery_candidate startup_pending_auth
branch_drift ff_eligible mux_session mux_attached session_head_mismatch
session_lock_live session_lock_stale live_intent_idle session_bare_orphan
session_bound_live session_bridge_live head_yielded
claims_links_complete
delegate_finalizable
mux_observation_unavailable session_lock_observation_unavailable
""".split())
_INT_FIELDS = frozenset("""
resume_count session_count controller_revision ahead behind dirty mux_clients
turn_count pr_count claims_link_count machine_identity_version
""".split())
_OBJECT_FIELDS = frozenset("""
execution_leg dispatch_attempt active_effort charter reciprocal_relation
current_profile_assignment closure pr fact_provenance mux_last_known claims_assets claims_projection
caller_state message_activity hydration
""".split())
_ARRAY_FIELDS = frozenset("""
controllers controller_findings live_session_ids stale_lock_pids claims_links sparse_paths
""".split())
_HISTORY_FIELDS = frozenset({
    "resources", "prs", "profile_assignments", "sessions", "handoffs",
    "journal", "history", "events", "ledger", "claims_graph",
})
_SCHEMA = """
CREATE TABLE IF NOT EXISTS worktrees_projection_owner (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    generation TEXT NOT NULL,
    writer_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS worktrees_projection_head (
    project TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    generation TEXT NOT NULL,
    revision INTEGER NOT NULL,
    observed_at REAL NOT NULL,
    row_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS worktrees_projection_row (
    project TEXT NOT NULL,
    worktree_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (project, worktree_id)
);
"""


def _identity(value: object, *, name: str) -> str:
    if (
        not isinstance(value, str) or not value or len(value.encode("utf-8")) > 256
        or value in {".", ".."} or any(part in value for part in ("/", "\\", "\x00"))
    ):
        raise ProjectionError(f"invalid {name}")
    return value


_SAFE_STR_LEN = MAX_TEXT_BYTES // 4
_INT64_MIN, _INT64_MAX = -(2**63), 2**63


def _bounded(value: object, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise ProjectionError("current row exceeds nesting bound")
    pending: list[tuple[Iterable[object], int]] = [((value,), depth)]
    while pending:
        children, item_depth = pending.pop()
        for child in children:
            if child is None or type(child) is bool:
                continue
            if isinstance(child, str):
                if len(child) > _SAFE_STR_LEN and len(child.encode("utf-8")) > MAX_TEXT_BYTES:
                    raise ProjectionError("current row exceeds text bound")
            elif type(child) is int:
                if not _INT64_MIN <= child < _INT64_MAX:
                    raise ProjectionError("current row exceeds integer bound")
            elif isinstance(child, float):
                if not math.isfinite(child):
                    raise ProjectionError("current row contains a non-finite number")
            elif isinstance(child, (dict, list)):
                if len(child) > MAX_COLLECTION_ITEMS:
                    raise ProjectionError("current row exceeds collection bound")
                next_depth = item_depth + 1
                if isinstance(child, dict):
                    for key in child:
                        if not isinstance(key, str) or key in _HISTORY_FIELDS:
                            raise ProjectionError("current row contains historical or invalid fields")
                        if next_depth > MAX_DEPTH:
                            raise ProjectionError("current row exceeds nesting bound")
                        if len(key) > _SAFE_STR_LEN and len(key.encode("utf-8")) > MAX_TEXT_BYTES:
                            raise ProjectionError("current row exceeds text bound")
                    if child:
                        pending.append((child.values(), next_depth))
                elif child:
                    if next_depth > MAX_DEPTH:
                        raise ProjectionError("current row exceeds nesting bound")
                    pending.append((child, next_depth))
            else:
                raise ProjectionError("current row contains a non-JSON value")


def _encode_row(row: dict[str, Any]) -> tuple[str, str]:
    if not isinstance(row, dict) or set(row) - ROW_FIELDS:
        raise ProjectionError("current row contains undeclared fields")
    wid = _identity(row.get("id"), name="worktree id")
    from .worktree_machine_identity import WorktreeMachineIdentityError, parse_machine_identity

    try:
        parse_machine_identity(row)
    except WorktreeMachineIdentityError as exc:
        raise ProjectionError(str(exc)) from exc
    for field, value in row.items():
        expected = (
            bool if field in _BOOL_FIELDS else
            int if field in _INT_FIELDS else
            dict if field in _OBJECT_FIELDS else
            list if field in _ARRAY_FIELDS else str
        )
        if value is not None and type(value) is not expected:
            raise ProjectionError(f"invalid current row field type: {field}")
    _bounded(row)
    payload = json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(payload.encode("utf-8")) > MAX_ROW_BYTES:
        raise ProjectionError("current row exceeds byte bound")
    return wid, payload


def _decode_row(wid: str, payload: str, *, validated: bool = False) -> dict[str, Any]:
    try:
        row: dict[str, Any] = json.loads(payload)
        if validated and isinstance(row, dict):
            identity = row.get("id")
        else:
            identity, _encoded = _encode_row(row)
    except (TypeError, json.JSONDecodeError, RecursionError) as exc:
        raise ProjectionError("invalid durable current row") from exc
    if identity != wid:
        raise ProjectionError("durable row identity mismatch")
    return row


@dataclass(frozen=True)
class _Publication:
    generation: str
    revision: int
    observed_at: float
    row_count: int
    rows: dict[str, str]
    index: SelectionIndex | None = None
    index_key: tuple[tuple[object, ...], ...] | None = None
    observations: dict[str, dict[str, Any]] | None = None
    semantic_revisions: dict[str, int] | None = None
    semantic_rows: dict[str, str] | None = None
    wire_platform: str | None = None
    latest_inputs: dict[str, str] | None = None
    row_identities: dict[str, dict[str, Any]] | None = None

    def read(
        self, ids: Iterable[str], *, quality: str, contract_version: int = 1,
        include_charter: bool = False,
    ) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        facts: list[dict[str, Any]] = []
        # prepare validates both complete wire forms before building a live publication.
        # Advisory publications have no index and must validate their durable bytes.
        validated = self.index is not None
        for wid in ids:
            row = _decode_row(wid, self.rows[wid], validated=validated)
            if not include_charter:
                row.pop("charter", None)
            if self.wire_platform is not None:
                row = {"platform": self.wire_platform, **row}
            value = (
                self.observations[wid] if self.observations is not None
                else observations.observation(row, self.revision)
            )
            semantic = None
            if contract_version == 2 or (self.index is None and self.observations is not None):
                semantic = {**observations.semantic_row(row), "semantic_revision": (
                    self.semantic_revisions[wid] if self.semantic_revisions is not None
                    else self.revision
                )}
            if self.index is None and self.observations is not None:
                assert semantic is not None
                observations.validate_rows([semantic], [value], self.revision)
            if contract_version == 2:
                assert semantic is not None
                if not validated:
                    observations.validate_wire_row(semantic)
                row = semantic
                facts.append(copy.deepcopy(value))
            else:
                row = observations.with_observation(row, value)
                if not validated:
                    _encode_row(row)
            rows.append(row)
        result: dict[str, Any] = {
            "worktrees": rows,
            "projection": {
                "schema_version": SCHEMA_VERSION,
                "generation": self.generation,
                "revision": self.revision,
                "observed_at": self.observed_at,
                "roster_count": self.row_count,
                "selected_count": len(rows),
                "quality": quality,
            },
        }
        if contract_version == 2:
            result["observations"] = facts
        return result


@dataclass(frozen=True)
class _PreparedPublication:
    writer_id: str
    project: str
    previous: _Publication | None
    publication: _Publication
    changed: dict[str, str]
    observation_rows: list[tuple[str, str, str]]
    reuse_index: bool
    index_diff: IndexDiff | None = None
    incremental_ids: frozenset[str] | None = None


class WorktreesProjection:
    """One resident publisher, atomic current roster replacement, no read compute."""

    def __init__(
        self, db_path: Path, *, generation: str | None = None,
        wire_platform: str | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        if wire_platform not in (None, "windows", "wsl", "linux"):
            raise ProjectionError("invalid reporting process platform")
        self.wire_platform = wire_platform
        self.generation = generation if generation is not None else uuid.uuid4().hex
        if (
            not isinstance(self.generation, str) or len(self.generation) != 32
            or any(c not in "0123456789abcdef" for c in self.generation)
        ):
            raise ProjectionError("invalid projection generation")
        self._publication_lock = threading.Lock()
        self._writer_lock = threading.Lock()
        self._projects: dict[str, _Publication] = {}
        self._closed = False
        self._superseded = False
        self._writer_id = uuid.uuid4().hex
        self._activated = False
        self._schema_ensured = False
        self._incremental_vacuum = False
        self._storage_maintenance_pending = False

    def _claim(self, conn: sqlite3.Connection, expected_generation: str | None) -> None:
        owner = conn.execute(
            "SELECT generation, writer_id FROM worktrees_projection_owner WHERE singleton=1",
        ).fetchone()
        if owner == (self.generation, self._writer_id):
            return
        if self._activated:
            with self._publication_lock:
                self._closed = True
                self._superseded = True
                self._projects.clear()
            raise ProjectionUnavailable("projection publisher was superseded")
        previous = None if owner is None else owner[0]
        if previous != expected_generation:
            raise ProjectionOwnershipChanged("projection owner generation changed")
        if previous == self.generation:
            raise ProjectionError("replacement publisher must use a new generation")
        conn.execute(
            "INSERT OR REPLACE INTO worktrees_projection_owner VALUES (1, ?, ?)",
            (self.generation, self._writer_id),
        )

    def activate(
        self, *, expected_generation: str | None = None,
        authority_check: Callable[[], bool] | None = None,
    ) -> None:
        """Claim after resident election/drain, comparing the previous owner.

        A newly elected monitor must explicitly name the prior generation.
        Constructing a second store or reading advisory data grants no authority.
        """
        if expected_generation is not None and (
            not isinstance(expected_generation, str) or len(expected_generation) != 32
            or any(c not in "0123456789abcdef" for c in expected_generation)
        ):
            raise ProjectionError("invalid previous projection generation")
        with self._writer_lock:
            if self._closed:
                raise ProjectionUnavailable("projection publisher is closed")
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.db_path, timeout=1.0)) as conn:
                with conn:
                    page_row = conn.execute("PRAGMA page_count").fetchone()
                    if page_row and page_row[0] == 0:
                        # Brand-new empty DB enables INCREMENTAL in O(1) with no VACUUM.
                        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.executescript(_SCHEMA + INDEX_SCHEMA + observations.SCHEMA)
                    conn.execute("BEGIN IMMEDIATE")
                    if authority_check is not None and not authority_check():
                        raise ProjectionUnavailable("projection publisher is no longer elected")
                    self._claim(conn, expected_generation)
                mode_row = conn.execute("PRAGMA auto_vacuum").fetchone()
                self._incremental_vacuum = bool(mode_row and mode_row[0] == 2)
                self._storage_maintenance_pending = True
            self._activated = True
            self._schema_ensured = True

    def maintain_storage(
        self,
        *,
        authority_check: Callable[[], bool] | None = None,
        should_yield: Callable[[], bool] | None = None,
        vacuum_pages: int = 256,
        max_duration_s: float = 0.1,
    ) -> bool:
        """Bounded, cancellable incremental freelist reclamation off critical locks.

        Runs ``PRAGMA incremental_vacuum(1)`` inside an atomic ``BEGIN IMMEDIATE``
        transaction after verifying ownership via :meth:`_claim`, so a superseded
        publisher can never compact a successor's database and no unbounded full
        ``VACUUM`` ever blocks activation or graceful drain. Full authority
        validation runs only at batch entry and before commit; inner-loop
        cancellation uses the cheap ``should_yield`` signal and deadline.
        """
        if not self._storage_maintenance_pending:
            return False
        if should_yield is not None and should_yield():
            return False
        if not self._writer_lock.acquire(blocking=False):
            return False
        try:
            with self._publication_lock:
                if self._closed:
                    return False
            if not self._activated or not self.db_path.exists():
                return False
            if authority_check is not None and not authority_check():
                return False
            with closing(sqlite3.connect(
                self.db_path, timeout=0.05, isolation_level=None,
            )) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if (should_yield is not None and should_yield()) or (
                        authority_check is not None and not authority_check()
                    ):
                        conn.execute("ROLLBACK")
                        return False
                    self._claim(conn, None)
                    mode_row = conn.execute("PRAGMA auto_vacuum").fetchone()
                    auto_vacuum = mode_row[0] if mode_row else 0
                    self._incremental_vacuum = auto_vacuum == 2
                    free_row = conn.execute("PRAGMA freelist_count").fetchone()
                    freelist_count = free_row[0] if free_row else 0
                    if auto_vacuum != 2 or freelist_count <= 0:
                        conn.execute("ROLLBACK")
                        self._storage_maintenance_pending = False
                        return False
                    target = min(freelist_count, max(1, int(vacuum_pages)))
                    deadline = time.monotonic() + max(0.0, float(max_duration_s))
                    reclaimed = 0
                    for step in range(target):
                        if step > 0 and (
                            time.monotonic() >= deadline
                            or (should_yield is not None and should_yield())
                        ):
                            break
                        conn.execute("PRAGMA incremental_vacuum(1)")
                        reclaimed += 1
                    if (
                        reclaimed == 0
                        or (should_yield is not None and should_yield())
                        or (authority_check is not None and not authority_check())
                    ):
                        conn.execute("ROLLBACK")
                        return False
                    conn.execute("COMMIT")
                    self._storage_maintenance_pending = (freelist_count - reclaimed) >= 64
                    return True
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        except (sqlite3.OperationalError, ProjectionUnavailable):
            return False
        finally:
            self._writer_lock.release()

    def publish(
        self, project: str, rows: Iterable[dict[str, Any]], *, observed_at: float,
        authority_check: Callable[[], bool] | None = None,
        publication_guard: Callable[[], AbstractContextManager[Any]] | None = None,
    ) -> None:
        prepared = self.prepare(project, rows, observed_at=observed_at)
        with publication_guard() if publication_guard is not None else nullcontext():
            self.publish_prepared(prepared, authority_check=authority_check)

    def _validate_wire(
        self, row: dict[str, Any], payload: str, sem_row: dict[str, Any],
        version: int, *, validate_v2: bool,
    ) -> None:
        adds_platform = self.wire_platform is not None and "platform" not in row
        if adds_platform:
            assert self.wire_platform is not None
            wire_row = {"platform": self.wire_platform, **row}
            if len(row) >= MAX_COLLECTION_ITEMS or len(payload.encode("utf-8")) + 24 > MAX_ROW_BYTES:
                _encode_row(wire_row)
            else:
                from .worktree_machine_identity import WorktreeMachineIdentityError, parse_machine_identity

                try:
                    parse_machine_identity(wire_row)
                except WorktreeMachineIdentityError as exc:
                    raise ProjectionError(str(exc)) from exc
        if validate_v2:
            wire_sem = {"platform": self.wire_platform, **sem_row} if adds_platform else sem_row
            observations.validate_wire_row({**wire_sem, "semantic_revision": version})

    def prepare(
        self, project: str, rows: Iterable[dict[str, Any]], *, observed_at: float,
    ) -> _PreparedPublication:
        project = _identity(project, name="project")
        if (
            type(observed_at) not in (int, float)
            or not 0 <= observed_at < 2**63
            or not math.isfinite(observed_at) or observed_at < 0
        ):
            raise ProjectionError("invalid projection observation timestamp")
        with self._publication_lock:
            if self._closed:
                raise ProjectionUnavailable("projection publisher is closed")
            previous = self._projects.get(project)
        encoded: dict[str, str] = {}
        latest_inputs: dict[str, str] = {}
        semantic_rows: dict[str, str] = {}
        identities: list[dict[str, Any]] = []
        facts: dict[str, dict[str, Any]] = {}
        versions: dict[str, int] = {}
        changed: dict[str, str] = {}
        observation_rows: list[tuple[str, str, str]] = []
        revision = previous.revision + 1 if previous is not None else 1
        same_platform = previous is not None and self.wire_platform == previous.wire_platform
        can_reuse_previous = (
            same_platform
            and previous is not None
            and previous.latest_inputs is not None
            and previous.semantic_rows is not None
            and previous.semantic_revisions is not None
            and previous.observations is not None
        )
        for row in rows:
            wid, payload = _encode_row(row)
            if wid in encoded:
                raise ProjectionError("duplicate current worktree identity")
            identities.append({field: row.get(field) for field in (
                "id", "status", "platform", "codename", "checkout_present",
            )})
            if (
                can_reuse_previous
                and previous is not None
                and previous.latest_inputs is not None
                and previous.latest_inputs.get(wid) == payload
            ):
                assert (
                    previous.semantic_rows is not None
                    and previous.semantic_revisions is not None
                    and previous.observations is not None
                )
                encoded[wid] = previous.rows[wid]
                latest_inputs[wid] = previous.latest_inputs[wid]
                semantic_rows[wid] = previous.semantic_rows[wid]
                versions[wid] = previous.semantic_revisions[wid]
                facts[wid] = previous.observations[wid]
                continue
            latest_inputs[wid] = payload
            sem_row = observations.semantic_row(row)
            sem_payload = json.dumps(
                sem_row, sort_keys=True, ensure_ascii=False,
                allow_nan=False, separators=(",", ":"),
            )
            semantic_rows[wid] = sem_payload
            old_payload = None if previous is None else previous.rows.get(wid)
            same = (
                old_payload is not None and previous is not None
                and previous.semantic_rows is not None
                and previous.semantic_rows[wid] == sem_payload
            )
            if same:
                assert previous is not None and previous.semantic_revisions is not None
                versions[wid] = previous.semantic_revisions[wid]
            else:
                versions[wid] = revision
            if not (same and same_platform and payload == old_payload):
                self._validate_wire(
                    row, payload, sem_row, versions[wid], validate_v2=not (same and same_platform),
                )
            prev_obs = (
                None if previous is None or previous.observations is None
                else previous.observations.get(wid)
            )
            new_obs = observations.observation(row, revision, prev_obs)
            facts[wid] = new_obs
            if same:
                assert old_payload is not None
                encoded[wid] = old_payload
            else:
                encoded[wid] = payload
                changed[wid] = payload
            if (
                previous is None
                or previous.observations is None
                or previous.semantic_revisions is None
                or new_obs != prev_obs
                or versions[wid] != previous.semantic_revisions.get(wid)
            ):
                observation_rows.append((project, wid, json.dumps({
                    "semantic_revision": versions[wid], **new_obs,
                }, separators=(",", ":"))))
        index_key = tuple(tuple(row.get(field) for field in (
            "id", "status", "platform", "codename", "checkout_present",
        )) for row in identities)
        index = previous.index if (
            previous is not None and previous.index_key == index_key
        ) else None
        reuse_index = index is not None
        index_diff: IndexDiff | None = None
        if index is None:
            prev_index = previous.index if previous is not None else None
            if prev_index is not None:
                index = SelectionIndex(identities, previous=prev_index)
                index_diff = index.diff(prev_index)
            else:
                index = SelectionIndex(identities)
        row_identities = {str(ident["id"]): ident for ident in identities}
        publication = _Publication(
            self.generation, revision, observed_at, len(encoded), encoded, index, index_key,
            facts, versions, semantic_rows, self.wire_platform, latest_inputs, row_identities,
        )
        return _PreparedPublication(
            self._writer_id, project, previous, publication, changed,
            observation_rows, reuse_index, index_diff,
        )

    def prepare_incremental(
        self, project: str, *, changed_rows: Iterable[dict[str, Any]],
        removed_ids: Iterable[str], observed_at: float, expected_revision: int | None = None,
    ) -> _PreparedPublication:
        """Prepare a delta publication over an existing live publication without re-encoding clean rows."""
        project = _identity(project, name="project")
        if (
            type(observed_at) not in (int, float)
            or not 0 <= observed_at < 2**63
            or not math.isfinite(observed_at) or observed_at < 0
        ):
            raise ProjectionError("invalid projection observation timestamp")
        with self._publication_lock:
            if self._closed:
                raise ProjectionUnavailable("projection publisher is closed")
            previous = self._projects.get(project)
        if (
            previous is None
            or previous.index is None
            or previous.wire_platform != self.wire_platform
            or previous.latest_inputs is None
            or previous.semantic_rows is None
            or previous.semantic_revisions is None
            or previous.observations is None
            or previous.row_identities is None
            or (expected_revision is not None and previous.revision != expected_revision)
        ):
            raise ProjectionUnavailable("incremental projection base is unavailable")

        encoded = dict(previous.rows)
        latest_inputs = dict(previous.latest_inputs)
        semantic_rows = dict(previous.semantic_rows)
        versions = dict(previous.semantic_revisions)
        facts = dict(previous.observations)
        row_identities = dict(previous.row_identities)

        index_changed = False
        for raw_removed in removed_ids:
            wid = _identity(raw_removed, name="worktree id")
            if wid in encoded:
                encoded.pop(wid, None)
                latest_inputs.pop(wid, None)
                semantic_rows.pop(wid, None)
                versions.pop(wid, None)
                facts.pop(wid, None)
                row_identities.pop(wid, None)
                index_changed = True

        revision = previous.revision + 1
        changed: dict[str, str] = {}
        touched_ids: set[str] = set()
        observation_rows: list[tuple[str, str, str]] = []
        for row in changed_rows:
            wid, payload = _encode_row(row)
            if wid in touched_ids:
                raise ProjectionError("duplicate current worktree identity")
            touched_ids.add(wid)
            ident = {field: row.get(field) for field in (
                "id", "status", "platform", "codename", "checkout_present",
            )}
            if row_identities.get(wid) != ident:
                row_identities[wid] = ident
                index_changed = True
            if previous.latest_inputs.get(wid) == payload and wid in encoded:
                continue
            latest_inputs[wid] = payload
            sem_row = observations.semantic_row(row)
            sem_payload = json.dumps(
                sem_row, sort_keys=True, ensure_ascii=False,
                allow_nan=False, separators=(",", ":"),
            )
            old_payload = previous.rows.get(wid)
            same = (
                old_payload is not None
                and previous.semantic_rows.get(wid) == sem_payload
            )
            semantic_rows[wid] = sem_payload
            versions[wid] = previous.semantic_revisions[wid] if same else revision
            if not (same and payload == old_payload):
                self._validate_wire(row, payload, sem_row, versions[wid], validate_v2=not same)
            prev_obs = previous.observations.get(wid)
            new_obs = observations.observation(row, revision, prev_obs)
            facts[wid] = new_obs
            if same:
                assert old_payload is not None
                encoded[wid] = old_payload
            else:
                encoded[wid] = payload
                changed[wid] = payload
            if new_obs != prev_obs or versions[wid] != previous.semantic_revisions.get(wid):
                observation_rows.append((project, wid, json.dumps({
                    "semantic_revision": versions[wid], **new_obs,
                }, separators=(",", ":"))))

        reuse_index = not index_changed
        index_diff: IndexDiff | None = None
        if reuse_index:
            index = previous.index
            index_key = previous.index_key
        else:
            ordered_idents = [row_identities[wid] for wid in encoded]
            index_key = tuple(tuple(item.get(field) for field in (
                "id", "status", "platform", "codename", "checkout_present",
            )) for item in ordered_idents)
            index = SelectionIndex(ordered_idents, previous=previous.index)
            index_diff = index.diff(previous.index)

        publication = _Publication(
            self.generation, revision, observed_at, len(encoded), encoded, index, index_key,
            facts, versions, semantic_rows, self.wire_platform, latest_inputs, row_identities,
        )
        return _PreparedPublication(
            self._writer_id, project, previous, publication, changed,
            observation_rows, reuse_index, index_diff, frozenset(touched_ids),
        )

    def publish_prepared(
        self, prepared: _PreparedPublication, *,
        authority_check: Callable[[], bool] | None = None,
    ) -> None:
        publication = prepared.publication
        with self._writer_lock:
            with self._publication_lock:
                if self._closed:
                    raise ProjectionUnavailable("projection publisher is closed")
                if (
                    prepared.writer_id != self._writer_id
                    or publication.generation != self.generation
                    or self._projects.get(prepared.project) is not prepared.previous
                ):
                    raise ProjectionUnavailable("current roster changed before publication")
            assert publication.index is not None
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            ensure_schema = not (
                self._schema_ensured
                and prepared.previous is not None
                and self.db_path.exists()
                and self.db_path.stat().st_size > 0
            )
            with closing(sqlite3.connect(self.db_path, timeout=1.0)) as conn, conn:
                reclaim_pages = self._commit(
                    conn, prepared.project, prepared.previous, publication.rows,
                    prepared.changed, prepared.observation_rows, publication.index,
                    prepared.reuse_index, publication.revision, publication.observed_at,
                    authority_check, ensure_schema=ensure_schema,
                    index_diff=prepared.index_diff,
                )
            if reclaim_pages:
                self._storage_maintenance_pending = True
            self._activated = True
            self._schema_ensured = True
            with self._publication_lock:
                self._projects[prepared.project] = publication

    def _commit(
        self, conn: sqlite3.Connection, project: str, previous: _Publication | None,
        encoded: dict[str, str], changed: dict[str, str],
        observation_rows: list[tuple[str, str, str]], index: SelectionIndex, reuse_index: bool,
        revision: int, observed_at: float, authority_check: Callable[[], bool] | None,
        *, ensure_schema: bool = True, index_diff: IndexDiff | None = None,
    ) -> bool:
        if ensure_schema:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA + INDEX_SCHEMA + observations.SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        if authority_check is not None and not authority_check():
            raise ProjectionUnavailable("projection publication is no longer elected")
        self._claim(conn, None)
        removed = (
            set(previous.rows) - encoded.keys() if previous is not None
            else {wid for (wid,) in conn.execute(
                "SELECT worktree_id FROM worktrees_projection_row WHERE project=?", (project,)
            )} - encoded.keys()
        )
        if removed:
            for table in ("row", "observation"):
                conn.executemany(
                    f"DELETE FROM worktrees_projection_{table} WHERE project=? AND worktree_id=?",
                    ((project, wid) for wid in removed),
                )
        if changed:
            conn.executemany(
                "INSERT INTO worktrees_projection_row VALUES (?, ?, ?) "
                "ON CONFLICT(project, worktree_id) DO UPDATE SET payload=excluded.payload",
                ((project, wid, payload) for wid, payload in changed.items()),
            )
        if observation_rows:
            conn.executemany(
                "INSERT INTO worktrees_projection_observation VALUES (?, ?, ?) "
                "ON CONFLICT(project, worktree_id) DO UPDATE SET payload=excluded.payload",
                observation_rows,
            )
        conn.execute(
            "INSERT OR REPLACE INTO worktrees_projection_observation_head VALUES (?, ?, ?)",
            (project, self.generation, revision),
        )
        conn.execute(
            "INSERT OR REPLACE INTO worktrees_projection_head VALUES (?, ?, ?, ?, ?, ?)",
            (project, NAMING_FREE_STORAGE_VERSION if self.wire_platform is not None
             else SCHEMA_VERSION, self.generation, revision,
             observed_at, len(encoded)),
        )
        index_deleted = False
        if not reuse_index:
            use_diff = index_diff if not ensure_schema else None
            index_deleted = index.persist(conn, project, diff=use_diff)
        return bool(removed or index_deleted)

    def read(
        self, project: str, *, worktree_id: str | None = None, codename: str | None = None,
        status_filter: str | None = None, platform_filter: str | None = None,
        include_missing: bool = True,
        contract_version: int = 1,
        empty: bool = False,
        wire_platform: str | None = None,
        include_charter: bool = False,
    ) -> dict[str, Any]:
        project = _identity(project, name="project")
        selection = Selection(
            status_filter, platform_filter, include_missing, worktree_id, codename, empty,
        )
        with self._publication_lock:
            publication = None if self._closed else self._projects.get(project)
        if publication is None or publication.index is None:
            raise ProjectionUnavailable("resident current roster is not published")
        if wire_platform is not None and wire_platform != publication.wire_platform:
            raise ProjectionUnavailable("reporting process platform changed")
        return publication.read(
            publication.index.select(selection), quality="current",
            contract_version=contract_version, include_charter=include_charter,
        )

    def current_revision(self, project: str) -> int | None:
        project = _identity(project, name="project")
        with self._publication_lock:
            publication = None if self._closed else self._projects.get(project)
        return None if publication is None or publication.index is None else publication.revision

    def published_ids(self, project: str) -> frozenset[str]:
        project = _identity(project, name="project")
        with self._publication_lock:
            publication = None if self._closed else self._projects.get(project)
        if publication is None or publication.index is None:
            raise ProjectionUnavailable("resident current roster is not published")
        return frozenset(publication.rows)

    def read_ids(
        self, project: str, ids: Iterable[str], *, contract_version: int = 2,
        include_charter: bool = False,
    ) -> dict[str, Any]:
        project = _identity(project, name="project")
        with self._publication_lock:
            publication = None if self._closed else self._projects.get(project)
        if publication is None or publication.index is None:
            raise ProjectionUnavailable("resident current roster is not published")
        selected = [wid for wid in ids if wid in publication.rows]
        return publication.read(
            selected, quality="current", contract_version=contract_version,
            include_charter=include_charter,
        )

    def published_projects(self) -> set[str]:
        with self._publication_lock:
            return set(self._projects)

    @property
    def superseded(self) -> bool:
        with self._publication_lock:
            return self._superseded

    def close(self) -> None:
        with self._writer_lock:
            with self._publication_lock:
                self._closed = True
                self._projects.clear()


def read_advisory(
    db_path: Path, project: str, *, worktree_id: str | None = None, codename: str | None = None,
    status_filter: str | None = None, platform_filter: str | None = None,
    include_missing: bool = True,
    contract_version: int = 1,
    empty: bool = False,
    wire_platform: str | None = None,
    include_charter: bool = False,
) -> dict[str, Any]:
    """Read only independent current slots; never create or recover the store."""
    project = _identity(project, name="project")
    selection = Selection(
        status_filter, platform_filter, include_missing, worktree_id, codename, empty,
    )
    try:
        with closing(sqlite3.connect(
            app_footprint.sqlite_file_uri(Path(db_path), "mode=ro"), uri=True, timeout=0.1,
        )) as conn:
            conn.execute("BEGIN")
            head = conn.execute(
                "SELECT CASE WHEN typeof(schema_version)='integer' THEN schema_version END, "
                "CASE WHEN length(CAST(generation AS BLOB))=32 THEN generation END, "
                "CASE WHEN typeof(revision)='integer' THEN revision END, "
                "CASE WHEN typeof(observed_at) IN ('real', 'integer') THEN observed_at END, "
                "CASE WHEN typeof(row_count)='integer' THEN row_count END "
                "FROM worktrees_projection_head WHERE project=?", (project,),
            ).fetchone()
            if head is None:
                raise ProjectionUnavailable("no durable current roster")
            version, generation, revision, observed_at, row_count = head
            if (
                version not in (SCHEMA_VERSION, NAMING_FREE_STORAGE_VERSION)
                or not isinstance(generation, str)
                or len(generation) != 32
                or any(c not in "0123456789abcdef" for c in generation)
                or type(revision) is not int or revision < 1
                or type(observed_at) not in (int, float) or not math.isfinite(observed_at)
                or observed_at < 0
                or type(row_count) is not int or row_count < 0
            ):
                raise ProjectionError("invalid durable publication metadata")
            selected_id, expected_count = durable_selection(conn, project, selection)
            has_observations = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='worktrees_projection_observation_head'",
            ).fetchone() is not None
            if has_observations:
                # An older elected writer may have published after this extension.
                # Its complete v1 publication wins; never reuse another incarnation's metadata.
                has_observations = conn.execute(
                    "SELECT generation, revision FROM worktrees_projection_observation_head "
                    "WHERE project=?", (project,),
                ).fetchone() == (generation, revision)
            parameters: tuple[object, ...] = (MAX_ROW_BYTES,)
            query = (
                "SELECT CASE WHEN length(CAST(r.worktree_id AS BLOB))<=256 "
                "THEN r.worktree_id END, CASE WHEN length(CAST(r.payload AS BLOB))<=? "
                "THEN r.payload END"
            )
            if has_observations:
                query += ", CASE WHEN length(CAST(o.payload AS BLOB))<=? THEN o.payload END"
                parameters += (MAX_ROW_BYTES,)
            query += " FROM worktrees_projection_row r "
            if has_observations:
                query += (
                    "LEFT JOIN worktrees_projection_observation o "
                    "ON o.project=r.project AND o.worktree_id=r.worktree_id "
                )
            parameters += (project,)
            if selected_id is not None:
                query += "WHERE r.project=? AND r.worktree_id=?"
                parameters += (selected_id,)
            else:
                query += (
                    "JOIN worktrees_projection_member m ON "
                    "m.project=r.project AND m.worktree_id=r.worktree_id "
                    "WHERE m.project=? AND m.scope=? ORDER BY m.ordinal"
                )
                parameters += (selection.scope,)
                if not expected_count:
                    query += " LIMIT 0"
            rows = conn.execute(query, parameters)
            encoded = {}
            facts, versions = {}, {}
            for stored in rows:
                wid, payload = stored[:2]
                if not isinstance(payload, str):
                    raise ProjectionError("durable current row exceeds byte bound")
                encoded[_identity(wid, name="worktree id")] = payload
                if has_observations:
                    try:
                        value = json.loads(stored[2])
                        if not isinstance(value, dict):
                            raise ProjectionError("invalid durable observation")
                        versions[wid] = value.pop("semantic_revision")
                        observations.validate_observation(value, revision)
                    except (TypeError, ValueError, KeyError) as exc:
                        raise ProjectionError("invalid durable observation") from exc
                    facts[wid] = value
            if len(encoded) != expected_count or (
                selection == Selection() and expected_count != row_count
            ):
                raise ProjectionError("incomplete durable current roster")
            publication = _Publication(
                generation, revision, observed_at, row_count, encoded,
                observations=facts if has_observations else None,
                semantic_revisions=versions if has_observations else None,
                wire_platform=wire_platform if version == NAMING_FREE_STORAGE_VERSION else None,
            )
            return publication.read(
                encoded, quality="advisory", contract_version=contract_version,
                include_charter=include_charter,
            )
    except (sqlite3.Error, OSError) as exc:
        raise ProjectionUnavailable(f"durable current roster unavailable: {exc}") from exc
