"""Original-fence recovery and original-ID readback under the actual replay lock."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import snapshot_batch_recovery as recovery
from agent_pull_requests import watch_replay_store as storage
from agent_pull_requests.snapshot_batch_state import BatchAdmission, STATE_FIELD, VERSION_FIELD, validate
from agent_pull_requests.watch_replay_store import ReplayCallerExpired, ReplayStore, ReplayStoreInvalid

KEY = "a" * 64
EXPIRES = 2000


def _store(root: Path, clock: list[float], *, selected: bool = True) -> ReplayStore:
    return ReplayStore(
        root, "test", clock=lambda: clock[0], repository_cache=True,
        repository_continuing=True, github_snapshot_batches=selected,
    )


def _pending(store: ReplayStore, *, recovery_id: str = "1" * 32) -> recovery.RecoverySelection:
    pending = BatchAdmission(store).begin(KEY, expires_at=EXPIRES)
    assert pending is not None
    return recovery.RecoverySelection(KEY, pending, recovery_id, "retain-unknown")


def _recover(store: ReplayStore, selection: recovery.RecoverySelection) -> recovery.RecoveryRecord:
    return recovery.recover(store, selection, lifecycle_checkpoint=lambda: None, expires_at=EXPIRES)


def test_v2_retains_original_scope_and_replay_while_later_observations_are_independent(
    tmp_path: Path,
) -> None:
    clock = [1000.]
    store = _store(tmp_path, clock)
    store.provision()
    initial = json.loads(store.path.read_bytes())
    assert initial[VERSION_FIELD] == 1
    assert initial[STATE_FIELD] == {"scopes": []}
    admission = BatchAdmission(store)
    completed = _pending(store)
    admission.finish(KEY, completed.pending, {
        "resource": "graphql-primary", "not_before": 1050., "reason": "primary-limit",
    }, expires_at=EXPIRES)
    clock[0] = 1100.
    original = _pending(store)
    assert admission.begin("b" * 64, expires_at=EXPIRES) is not None
    before = json.loads(store.path.read_bytes())
    clock[0] = 1150.
    result = _recover(store, original)
    after = json.loads(store.path.read_bytes())
    assert after.pop(VERSION_FIELD) == 2 and before.pop(VERSION_FIELD) == 1
    original_state = before.pop(STATE_FIELD)
    migrated_state = after.pop(STATE_FIELD)
    assert before == after
    assert result == {
        **original_state["scopes"][0],
        "recovery_id": original.recovery_id, "recorded_at": 1150., "disposition": "outcome-unknown",
    }
    assert migrated_state == {
        "scopes": [
            {**original_state["scopes"][0], "pending": None, "observed_at": 1150.},
            original_state["scopes"][1],
        ],
        "recoveries": [result],
    }
    with pytest.raises(ValueError, match="invalid bounded snapshot batch state"):
        validate(migrated_state)
    persisted = store.path.read_bytes()
    with pytest.raises(ReplayStoreInvalid):
        _store(tmp_path, clock, selected=False).sweep_timeouts(expires_at=EXPIRES)
    assert store.path.read_bytes() == persisted

    restarted = _store(tmp_path, clock)
    admission = BatchAdmission(restarted)
    clock[0] = 1149.
    assert not admission.allowed(KEY, query=True, expires_at=EXPIRES)
    clock[0] = 1150.
    throttled = _pending(restarted, recovery_id="2" * 32)
    admission.finish(KEY, throttled.pending, {
        "resource": "shared-secondary", "not_before": 1200., "reason": "secondary-limit",
    }, expires_at=EXPIRES)
    assert not admission.allowed(KEY, query=False, expires_at=EXPIRES)
    assert admission.begin(KEY, expires_at=EXPIRES) is None
    clock[0] = 1200.
    valid = _pending(restarted)
    admission.finish(KEY, valid.pending, None, expires_at=EXPIRES)
    unresolved = _pending(restarted)
    assert unresolved.pending != original.pending
    persisted = store.path.read_bytes()
    with pytest.raises(ValueError, match="use original readback"):
        _recover(restarted, original)
    assert recovery.read_recovery(restarted, original, expires_at=EXPIRES) == result
    with pytest.raises(ValueError, match="readback selection differs"):
        recovery.read_recovery(restarted, replace(original, pending=unresolved.pending), expires_at=EXPIRES)
    assert not BatchAdmission(_store(tmp_path, clock)).allowed(KEY, query=False, expires_at=EXPIRES)
    assert store.path.read_bytes() == persisted


def test_failed_recovery_does_not_change_fence_or_provision_a_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.]
    store = _store(tmp_path, clock)
    store.provision()
    original = _pending(store)
    before = store.path.read_bytes()
    for different in (replace(original, key="b" * 64), replace(original, pending="f" * 32)):
        with pytest.raises(ValueError, match="fence differs"):
            _recover(store, different)
    assert recovery.read_recovery(store, original, expires_at=EXPIRES) is None
    clock[0] = 999.
    with pytest.raises(ValueError, match="backwards"):
        _recover(store, original)
    clock[0] = 1000.
    before_validate = store._validate_owner

    def expire_after_transition(document: dict[str, Any]) -> None:
        before_validate(document)
        if document[VERSION_FIELD] == 2:
            clock[0] = EXPIRES

    monkeypatch.setattr(store, "_validate_owner", expire_after_transition)
    with pytest.raises(ReplayCallerExpired):
        _recover(store, original)
    assert store.path.read_bytes() == before


def test_lost_committed_response_can_only_be_reconciled_by_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.]
    store = _store(tmp_path, clock)
    store.provision()
    original = _pending(store)
    write = storage._atomic_write_json

    def lose_response(*args: Any, **kwargs: Any) -> None:
        write(*args, **kwargs)
        raise OSError("synthetic lost result after durable commit")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_atomic_write_json", lose_response)
        with pytest.raises(OSError):
            _recover(store, original)
    before = store.path.read_bytes()
    record = recovery.read_recovery(_store(tmp_path, clock), original, expires_at=EXPIRES)
    assert record is not None and record["pending"] == original.pending
    assert record["disposition"] == "outcome-unknown"
    assert store.path.read_bytes() == before


def test_capacity_refuses_without_pruning_prior_uncertainty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.]
    store = _store(tmp_path, clock)
    store.provision()
    monkeypatch.setattr(recovery, "MAX_RECOVERIES", 1)
    first = _pending(store)
    accepted = _recover(store, first)
    later = _pending(store, recovery_id="2" * 32)
    before = store.path.read_bytes()
    with pytest.raises(ValueError, match="capacity exhausted"):
        _recover(store, later)
    assert recovery.read_recovery(store, first, expires_at=EXPIRES) == accepted
    assert recovery.read_recovery(store, later, expires_at=EXPIRES) is None
    assert store.path.read_bytes() == before


def test_full_history_recovery_archives_exact_receipts_before_releasing_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store(tmp_path, [1000.])
    store.provision()
    monkeypatch.setattr(recovery, "MAX_RECOVERIES", 1)
    first = _pending(store)
    original = _recover(store, first)
    later = _pending(store, recovery_id="2" * 32)
    before = store.path.read_bytes()

    def interrupt(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("interrupted before updating active history")

    def rotate() -> recovery.RecoveryRecord:
        return recovery.recover(
            store, later, lifecycle_checkpoint=lambda: None, expires_at=EXPIRES,
            archive_full_history=True,
        )

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_atomic_write_json", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            rotate()

    assert store.path.read_bytes() == before
    assert recovery.read_recovery(store, first, expires_at=EXPIRES) == original
    assert recovery.read_recovery(store, later, expires_at=EXPIRES) is None

    new = rotate()
    after = json.loads(store.path.read_bytes())
    assert after[VERSION_FIELD] == 2  # The old image can still read this bounded ledger.
    validate(after[STATE_FIELD], version=2)
    assert after[STATE_FIELD]["recoveries"] == [new]
    assert after[STATE_FIELD]["scopes"][0]["pending"] is None
    assert recovery.read_recovery(store, first, expires_at=EXPIRES) == original
    assert recovery.read_recovery(store, later, expires_at=EXPIRES) == new

    next_pending = _pending(store, recovery_id="3" * 32)
    gen1_bytes = (tmp_path / recovery.RECOVERY_ARCHIVE_FILE).read_bytes()
    third = recovery.recover(
        store, next_pending, lifecycle_checkpoint=lambda: None, expires_at=EXPIRES,
        archive_full_history=True,
    )
    after_gen2 = json.loads(store.path.read_bytes())
    assert after_gen2[VERSION_FIELD] == 3
    validate(after_gen2[STATE_FIELD], version=3)
    assert len(after_gen2[STATE_FIELD]["archived_generations"]) == 2
    assert (tmp_path / recovery.RECOVERY_ARCHIVE_FILE).read_bytes() == gen1_bytes
    assert recovery.archive_path_for_generation(tmp_path, 2).is_file()
    assert recovery.read_recovery(store, first, expires_at=EXPIRES) == original
    assert recovery.read_recovery(store, later, expires_at=EXPIRES) == new
    assert recovery.read_recovery(store, next_pending, expires_at=EXPIRES) == third
    with pytest.raises(ValueError, match="invalid bounded snapshot batch state"):
        validate(after_gen2[STATE_FIELD], version=2)


def test_multi_generation_archive_rotates_repeatedly_handles_retry_and_enforces_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.]
    store = _store(tmp_path, clock)
    store.provision()
    monkeypatch.setattr(recovery, "MAX_RECOVERIES", 1)
    monkeypatch.setattr(recovery, "MAX_ARCHIVE_GENERATIONS", 3)

    # Gen 1 active -> Gen 1 archived, Gen 2 active.
    s1 = _pending(store, recovery_id="1" * 32)
    r1 = _recover(store, s1)
    clock[0] = 1010.
    s2 = _pending(store, recovery_id="2" * 32)
    r2 = recovery.recover(
        store, s2, lifecycle_checkpoint=lambda: None, expires_at=EXPIRES, archive_full_history=True,
    )
    # Gen 2 archived -> v3 manifest (2 generations), Gen 3 active.
    clock[0] = 1020.
    s3 = _pending(store, recovery_id="3" * 32)
    r3 = recovery.recover(
        store, s3, lifecycle_checkpoint=lambda: None, expires_at=EXPIRES, archive_full_history=True,
    )

    # Simulate crash AFTER publishing generation 3 (at exact MAX_ARCHIVE_GENERATIONS=3 cap)
    # and BEFORE replacing watch-replay.json. Exact retry MUST succeed without writing gen 4.
    clock[0] = 1030.
    s4 = _pending(store, recovery_id="4" * 32)
    original_replace = storage._atomic_write_json
    write_count = 0

    def fail_on_replay_replace(path: Path, data: object, **kwargs: Any) -> None:
        nonlocal write_count
        write_count += 1
        if path == store.path:
            raise OSError("crash before replay replacement")
        original_replace(path, data, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_atomic_write_json", fail_on_replay_replace)
        with pytest.raises(OSError, match="crash before replay replacement"):
            recovery.recover(
                store, s4, lifecycle_checkpoint=lambda: None, expires_at=EXPIRES, archive_full_history=True,
            )

    assert recovery.archive_path_for_generation(tmp_path, 3).is_file()
    assert recovery.read_recovery(store, s3, expires_at=EXPIRES) == r3
    assert recovery.read_recovery(store, s4, expires_at=EXPIRES) is None

    # Exact retry at cap succeeds and commits generation 3 into v3 manifest.
    r4 = recovery.recover(
        store, s4, lifecycle_checkpoint=lambda: None, expires_at=EXPIRES, archive_full_history=True,
    )
    assert not recovery.archive_path_for_generation(tmp_path, 4).exists()
    doc = json.loads(store.path.read_bytes())
    assert doc[VERSION_FIELD] == 3
    assert [g["generation"] for g in doc[STATE_FIELD]["archived_generations"]] == [1, 2, 3]
    for sel, expected in ((s1, r1), (s2, r2), (s3, r3), (s4, r4)):
        assert recovery.read_recovery(store, sel, expires_at=EXPIRES) == expected

    # Next archival beyond MAX_ARCHIVE_GENERATIONS=3 fails closed without overwriting any archive.
    clock[0] = 1040.
    s5 = _pending(store, recovery_id="5" * 32)
    with pytest.raises(ValueError, match="archive capacity exhausted"):
        recovery.recover(
            store, s5, lifecycle_checkpoint=lambda: None, expires_at=EXPIRES, archive_full_history=True,
        )
    assert recovery.read_recovery(store, s5, expires_at=EXPIRES) is None


def test_multi_generation_archive_rejects_missing_tampered_partial_overlap_and_malformed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.]
    store = _store(tmp_path, clock)
    store.provision()
    monkeypatch.setattr(recovery, "MAX_RECOVERIES", 2)

    s1 = _pending(store, recovery_id="1" * 32)
    r1 = _recover(store, s1)
    clock[0] = 1010.
    s2 = _pending(store, recovery_id="2" * 32)
    _recover(store, s2)
    clock[0] = 1020.
    s3 = _pending(store, recovery_id="3" * 32)
    recovery.recover(
        store, s3, lifecycle_checkpoint=lambda: None, expires_at=EXPIRES, archive_full_history=True,
    )
    clock[0] = 1030.
    s4 = _pending(store, recovery_id="4" * 32)
    _recover(store, s4)
    clock[0] = 1040.
    s5 = _pending(store, recovery_id="5" * 32)
    recovery.recover(
        store, s5, lifecycle_checkpoint=lambda: None, expires_at=EXPIRES, archive_full_history=True,
    )

    # 1. Malformed archive filename in store root is rejected.
    malformed = tmp_path / "snapshot-query-recoveries.02.json"
    malformed.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid snapshot query recovery archive"):
        recovery.read_recovery(store, s1, expires_at=EXPIRES)
    malformed.unlink()

    # 2. Tampered committed generation fails SHA-256 manifest verification.
    gen2 = recovery.archive_path_for_generation(tmp_path, 2)
    gen2_orig = gen2.read_bytes()
    gen2.write_bytes(gen2_orig + b" ")
    with pytest.raises(ValueError, match="digest mismatch"):
        recovery.read_recovery(store, s1, expires_at=EXPIRES)

    # 3. Missing committed tail generation is detected instead of silently returning None.
    gen2.unlink()
    with pytest.raises(ValueError, match="committed snapshot query recovery archive missing"):
        recovery.read_recovery(store, s3, expires_at=EXPIRES)
    gen2.write_bytes(gen2_orig)

    # 4. Partial overlap between active ledger and earlier archive (by ID or fence) is rejected.
    doc_orig = store.path.read_bytes()
    corrupted = json.loads(doc_orig)
    corrupted[STATE_FIELD]["recoveries"].append(dict(r1))
    store.path.write_text(json.dumps(corrupted), encoding="utf-8")
    with pytest.raises(ValueError, match="overlaps archive"):
        recovery.read_recovery(store, s5, expires_at=EXPIRES)

    corrupted_fence = json.loads(doc_orig)
    corrupted_fence[STATE_FIELD]["recoveries"].append({**r1, "recovery_id": "9" * 32})
    store.path.write_text(json.dumps(corrupted_fence), encoding="utf-8")
    with pytest.raises(ValueError, match="overlaps archive"):
        recovery.read_recovery(store, s5, expires_at=EXPIRES)

    # 4b. On v3 volumes, a full active ledger equal to the newest COMMITTED archive
    # MUST be rejected (retry exemption applies only to an uncommitted gen K+1).
    committed_gen2_rows = json.loads(gen2_orig)["recoveries"]
    corrupted_full_committed = json.loads(doc_orig)
    corrupted_full_committed[STATE_FIELD]["recoveries"] = committed_gen2_rows
    store.path.write_text(json.dumps(corrupted_full_committed), encoding="utf-8")
    with pytest.raises(ValueError, match="overlaps archive"):
        recovery.read_recovery(store, s5, expires_at=EXPIRES)
    store.path.write_bytes(doc_orig)

    # 5. Stale-pending automatic recovery on v3 volume preserves v3 + archived_generations.
    clock[0] = 1050.
    pending = BatchAdmission(store).begin(KEY, expires_at=EXPIRES)
    assert pending is not None
    clock[0] = 1400.
    auto = recovery.recover_stale_pending(
        store, KEY, cooldown_seconds=300, backoff_seconds=60, expires_at=EXPIRES,
    )
    assert auto is not None
    after_auto = json.loads(store.path.read_bytes())
    assert after_auto[VERSION_FIELD] == 3
    assert len(after_auto[STATE_FIELD]["archived_generations"]) == 2
    assert recovery.read_recovery(store, s1, expires_at=EXPIRES) == r1

    # 6. Archive validation runs outside the shared replay lock for both read and recover.
    in_tx = [False]
    orig_tx = store._review_transaction
    orig_load = recovery._load_and_validate_archives
    lock_states: list[bool] = []

    def tracked_tx(*args: Any, **kwargs: Any) -> Any:
        in_tx[0] = True
        try:
            return orig_tx(*args, **kwargs)
        finally:
            in_tx[0] = False

    def tracked_load(*args: Any, **kwargs: Any) -> Any:
        lock_states.append(in_tx[0])
        return orig_load(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_review_transaction", tracked_tx)
        patch.setattr(recovery, "_load_and_validate_archives", tracked_load)
        assert recovery.read_recovery(store, s1, expires_at=EXPIRES) == r1
        clock[0] = 1500.
        s6 = _pending(store, recovery_id="6" * 32)
        recovery.recover(
            store, s6, lifecycle_checkpoint=lambda: None, expires_at=EXPIRES,
            archive_full_history=True,
        )
    assert lock_states == [False, False]


def test_read_recovery_retries_on_concurrent_rotation_and_rechecks_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.]
    store = _store(tmp_path, clock)
    store.provision()
    monkeypatch.setattr(recovery, "MAX_RECOVERIES", 1)

    s1 = _pending(store, recovery_id="1" * 32)
    r1 = _recover(store, s1)
    clock[0] = 1010.
    s2 = _pending(store, recovery_id="2" * 32)
    r2 = recovery.recover(
        store, s2, lifecycle_checkpoint=lambda: None, expires_at=EXPIRES, archive_full_history=True,
    )

    # 1. Simulate a concurrent rotation happening AFTER read_recovery snapshots v2
    # replay metadata and BEFORE archive validation reads disk: gen 2 is published
    # and watch-replay.json advances to v3. read_recovery MUST resnapshot and succeed.
    clock[0] = 1020.
    s3 = _pending(store, recovery_id="3" * 32)
    orig_load = recovery._load_and_validate_archives
    rotated = [False]

    def rotate_before_first_load(st: ReplayStore, doc: dict[str, Any]) -> Any:
        if not rotated[0]:
            rotated[0] = True
            recovery.recover(
                store, s3, lifecycle_checkpoint=lambda: None, expires_at=EXPIRES,
                archive_full_history=True,
            )
        return orig_load(st, doc)

    with monkeypatch.context() as patch:
        patch.setattr(recovery, "_load_and_validate_archives", rotate_before_first_load)
        assert recovery.read_recovery(store, s1, expires_at=EXPIRES) == r1
        assert recovery.read_recovery(store, s2, expires_at=EXPIRES) == r2
    assert rotated[0] is True

    # 2. Caller authority / deadline MUST be rechecked after archive validation.
    withdrawn = [False]

    def checkpoint() -> None:
        if withdrawn[0]:
            raise PermissionError("caller withdrawn during archive validation")

    def withdraw_during_load(st: ReplayStore, doc: dict[str, Any]) -> Any:
        res = orig_load(st, doc)
        withdrawn[0] = True
        return res

    with monkeypatch.context() as patch:
        patch.setattr(recovery, "_load_and_validate_archives", withdraw_during_load)
        with pytest.raises(PermissionError, match="caller withdrawn"):
            recovery.read_recovery(store, s1, expires_at=EXPIRES, checkpoint=checkpoint)

    def expire_during_load(st: ReplayStore, doc: dict[str, Any]) -> Any:
        res = orig_load(st, doc)
        clock[0] = EXPIRES
        return res

    with monkeypatch.context() as patch:
        patch.setattr(recovery, "_load_and_validate_archives", expire_during_load)
        with pytest.raises(ReplayCallerExpired):
            recovery.read_recovery(store, s1, expires_at=EXPIRES)


@pytest.mark.parametrize("failure", ["withdrawn", "backwards"])
def test_commit_rechecks_current_lifecycle_and_clock_without_clearing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    clock = [1000.]
    store = _store(tmp_path, clock)
    store.provision()
    original = _pending(store)
    before = store.path.read_bytes()
    validate_owner = store._validate_owner
    withdrawn = False

    def interrupt_after_transition(document: dict[str, Any]) -> None:
        nonlocal withdrawn
        validate_owner(document)
        if document[VERSION_FIELD] == 2:
            if failure == "backwards":
                clock[0] = 999.
            else:
                withdrawn = True

    def lifecycle() -> None:
        if withdrawn:
            raise PermissionError("fixture owner withdrawn")

    monkeypatch.setattr(store, "_validate_owner", interrupt_after_transition)
    with pytest.raises((PermissionError, ValueError)):
        recovery.recover(
            store, original, lifecycle_checkpoint=lifecycle, expires_at=EXPIRES,
        )
    assert store.path.read_bytes() == before


@pytest.mark.parametrize("failure", ["withdrawn", "expired", "backwards", "lock"])
def test_staged_recovery_cannot_replace_after_its_authority_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from single_instance_lease import OperationOwnershipError

    clock = [1000.]
    store = _store(tmp_path, clock)
    store.provision()
    original = _pending(store)
    before = store.path.read_bytes()
    fsync = os.fsync
    staged = withdrawn = False

    def interrupt_staging(descriptor: int) -> None:
        nonlocal staged, withdrawn
        fsync(descriptor)
        if staged:
            return
        staged = True
        if failure == "withdrawn":
            withdrawn = True
        elif failure == "expired":
            clock[0] = EXPIRES
        elif failure == "backwards":
            clock[0] = 999.
        else:
            replacement = tmp_path / "replacement.lock"
            replacement.write_bytes(b"")
            replacement.replace(tmp_path / "watch-replay.lock")

    def lifecycle() -> None:
        if withdrawn:
            raise PermissionError("fixture owner withdrawn during staging")

    expected = {
        "withdrawn": PermissionError, "expired": ReplayCallerExpired,
        "backwards": ValueError, "lock": OperationOwnershipError,
    }
    monkeypatch.setattr(os, "fsync", interrupt_staging)
    with pytest.raises(expected[failure]):
        recovery.recover(
            store, original, lifecycle_checkpoint=lifecycle, expires_at=EXPIRES,
        )
    assert staged and store.path.read_bytes() == before


def test_recover_stale_pending_enforces_cooldown_backoff_audit_and_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.]
    store = ReplayStore(
        tmp_path, "test", clock=lambda: clock[0], repository_cache=True,
        repository_continuing=True, github_snapshot_batches=True,
        stale_pending_cooldown_seconds=300,
    )
    store.provision()
    admission = BatchAdmission(store)
    # Seed an existing primary hold (1600) that recovery must never shorten.
    first = admission.begin(KEY, expires_at=5000)
    assert first is not None
    admission.finish(KEY, first, {
        "resource": "graphql-primary", "not_before": 1600., "reason": "primary-limit",
    }, expires_at=5000)
    clock[0] = 1600.
    pending = admission.begin(KEY, expires_at=5000)
    assert pending is not None
    before_bytes = store.path.read_bytes()

    # Backwards clock and pre-cooldown checks must leave state byte-identical.
    clock[0] = 1599.
    assert recovery.recover_stale_pending(
        store, KEY, cooldown_seconds=300, backoff_seconds=60, expires_at=5000,
    ) is None
    clock[0] = 1899.
    assert recovery.recover_stale_pending(
        store, KEY, cooldown_seconds=300, backoff_seconds=60, expires_at=5000,
    ) is None
    assert store.path.read_bytes() == before_bytes
    assert not admission.allowed(KEY, query=False, expires_at=5000)

    # At cooldown boundary (1600 + 300 = 1900): transitions to v2 with outcome-unknown
    # and enforces secondary_until >= 1960 without shortening primary_until.
    clock[0] = 1900.
    record = recovery.recover_stale_pending(
        store, KEY, cooldown_seconds=300, backoff_seconds=60, expires_at=5000,
    )
    assert record is not None
    assert record["key"] == KEY and record["pending"] == pending
    assert record["observed_at"] == 1600. and record["recorded_at"] == 1900.
    assert record["primary_until"] == 1600. and record["secondary_until"] == 0
    assert record["disposition"] == "outcome-unknown"
    readback = recovery.read_recovery(
        store, recovery.RecoverySelection(KEY, pending, record["recovery_id"], "retain-unknown"),
        expires_at=5000,
    )
    assert readback == record

    # Still withheld during the explicit post-recovery backoff window (1900..1959).
    clock[0] = 1959.
    assert not admission.allowed(KEY, query=False, expires_at=5000)
    assert admission.begin(KEY, expires_at=5000) is None

    # Re-probe admitted once backoff window elapses (1960).
    clock[0] = 1960.
    assert admission.allowed(KEY, query=True, expires_at=5000)
    second = admission.begin(KEY, expires_at=5000)
    assert second is not None and second != pending

    # Explicit archive_full_history=False still fails closed at MAX_RECOVERIES.
    monkeypatch.setattr(recovery, "MAX_RECOVERIES", 1)
    clock[0] = 3000.
    at_capacity = store.path.read_bytes()
    assert recovery.recover_stale_pending(
        store, KEY, cooldown_seconds=300, backoff_seconds=60, expires_at=5000,
        archive_full_history=False,
    ) is None
    assert store.path.read_bytes() == at_capacity
    assert not admission.allowed(KEY, query=False, expires_at=5000)

    # Default archive_full_history=True archives gen 1, preserves prior receipts,
    # enforces backoff, and slides the archive window past MAX_ARCHIVE_GENERATIONS=1.
    monkeypatch.setattr(recovery, "MAX_ARCHIVE_GENERATIONS", 1)
    rotated = recovery.recover_stale_pending(
        store, KEY, cooldown_seconds=300, backoff_seconds=60, expires_at=5000,
    )
    assert rotated is not None
    assert rotated["pending"] == second and rotated["recorded_at"] == 3000.
    assert (tmp_path / recovery.RECOVERY_ARCHIVE_FILE).is_file()
    assert recovery.read_recovery(
        store, recovery.RecoverySelection(KEY, pending, record["recovery_id"], "retain-unknown"),
        expires_at=5000,
    ) == record
    assert recovery.read_recovery(
        store, recovery.RecoverySelection(KEY, second, rotated["recovery_id"], "retain-unknown"),
        expires_at=5000,
    ) == rotated
    clock[0] = 3060.
    third = admission.begin(KEY, expires_at=5000)
    assert third is not None and third != second
    clock[0] = 3400.
    slid = recovery.recover_stale_pending(
        store, KEY, cooldown_seconds=300, backoff_seconds=60, expires_at=5000,
    )
    assert slid is not None and slid["pending"] == third
    assert not (tmp_path / recovery.RECOVERY_ARCHIVE_FILE).exists()
    assert recovery.archive_path_for_generation(tmp_path, 2).is_file()
    doc_slid = json.loads(store.path.read_bytes())
    assert doc_slid[VERSION_FIELD] == 3
    assert [g["generation"] for g in doc_slid[STATE_FIELD]["archived_generations"]] == [2]
    assert recovery.read_recovery(
        store, recovery.RecoverySelection(KEY, second, rotated["recovery_id"], "retain-unknown"),
        expires_at=5000,
    ) == rotated
    assert recovery.read_recovery(
        store, recovery.RecoverySelection(KEY, third, slid["recovery_id"], "retain-unknown"),
        expires_at=5000,
    ) == slid
    clock[0] = 3460.
    assert admission.allowed(KEY, query=True, expires_at=5000)


def test_stale_pending_auto_archives_multi_generation_out_of_lock_and_restores_begin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full ledgers self-heal across generations via begin_outcome without manual stop."""
    from agent_pull_requests.snapshot_batch_state import BatchDeferral

    clock = [1000.]
    store = ReplayStore(
        tmp_path, "test", clock=lambda: clock[0], repository_cache=True,
        repository_continuing=True, github_snapshot_batches=True,
        stale_pending_cooldown_seconds=300,
    )
    store.provision()
    monkeypatch.setattr(recovery, "MAX_RECOVERIES", 1)
    monkeypatch.setattr(recovery, "MAX_ARCHIVE_GENERATIONS", 2)
    admission = BatchAdmission(store)

    # Track that archive validation/writing happens strictly outside _review_transaction.
    in_tx = [False]
    orig_tx = store._review_transaction
    orig_load = recovery._load_and_validate_archives
    lock_states: list[bool] = []

    def tracked_tx(*args: Any, **kwargs: Any) -> Any:
        in_tx[0] = True
        try:
            return orig_tx(*args, **kwargs)
        finally:
            in_tx[0] = False

    def tracked_load(*args: Any, **kwargs: Any) -> Any:
        lock_states.append(in_tx[0])
        return orig_load(*args, **kwargs)

    monkeypatch.setattr(store, "_review_transaction", tracked_tx)
    monkeypatch.setattr(recovery, "_load_and_validate_archives", tracked_load)

    # First stale fence fills the active ledger (v2, 1/1 active, 0 archives).
    p1 = admission.begin(KEY, expires_at=9000)
    assert p1 is not None
    clock[0] = 1300.
    assert admission.begin_outcome(KEY, expires_at=9000) == BatchDeferral(
        "native-admission-recovery-cooldown", 1360.,
    )
    r1 = json.loads(store.path.read_bytes())[STATE_FIELD]["recoveries"][0]
    assert lock_states == []

    # Second stale fence triggers generation 1 archive via begin_outcome (still v2).
    clock[0] = 1360.
    p2 = admission.begin(KEY, expires_at=9000)
    assert p2 is not None
    clock[0] = 1660.
    assert admission.begin_outcome(KEY, expires_at=9000) == BatchDeferral(
        "native-admission-recovery-cooldown", 1720.,
    )
    assert lock_states == [False]
    doc2 = json.loads(store.path.read_bytes())
    assert doc2[VERSION_FIELD] == 2
    assert (tmp_path / recovery.RECOVERY_ARCHIVE_FILE).is_file()
    r2 = doc2[STATE_FIELD]["recoveries"][0]

    # Third stale fence simulates crash after gen 2 archive write before watch-replay update,
    # then retries cleanly via begin_outcome (advancing to v3 with 2 committed generations).
    clock[0] = 1720.
    p3 = admission.begin(KEY, expires_at=9000)
    assert p3 is not None
    clock[0] = 2020.
    orig_write = storage._atomic_write_json
    fail_replay = [True]

    def interrupt_replay(path: Path, payload: Any, *args: Any, **kwargs: Any) -> None:
        if path == store.path and fail_replay[0]:
            fail_replay[0] = False
            raise OSError("synthetic crash after archive write")
        orig_write(path, payload, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_atomic_write_json", interrupt_replay)
        with pytest.raises(OSError, match="synthetic crash"):
            admission.begin_outcome(KEY, expires_at=9000)
    assert recovery.archive_path_for_generation(tmp_path, 2).is_file()
    assert json.loads(store.path.read_bytes())[VERSION_FIELD] == 2

    # Retry reuses the verified generation 2 archive and advances to v3 cleanly.
    assert admission.begin_outcome(KEY, expires_at=9000) == BatchDeferral(
        "native-admission-recovery-cooldown", 2080.,
    )
    assert lock_states == [False, False, False]
    doc3 = json.loads(store.path.read_bytes())
    assert doc3[VERSION_FIELD] == 3
    assert len(doc3[STATE_FIELD]["archived_generations"]) == 2
    r3 = doc3[STATE_FIELD]["recoveries"][0]

    # All three receipts remain intact and readable across archives + active ledger.
    for sel_p, rec in ((p1, r1), (p2, r2), (p3, r3)):
        assert recovery.read_recovery(
            store, recovery.RecoverySelection(KEY, sel_p, rec["recovery_id"], "retain-unknown"),
            expires_at=9000,
        ) == rec

    # Observation resumes after the 60s backoff; rotating past MAX_ARCHIVE_GENERATIONS=2
    # slides the committed archive window to [2, 3], prunes superseded gen 1, and tolerates
    # both crash-before-commit retry and leftover pre-window files.
    clock[0] = 2080.
    p4 = admission.begin(KEY, expires_at=9000)
    assert p4 is not None
    clock[0] = 2380.
    assert admission.allowed_with_stale_check(KEY, query=False, expires_at=9000) == (False, True)
    fail_slide = [True]

    def interrupt_slide(path: Path, payload: Any, *args: Any, **kwargs: Any) -> None:
        if path == store.path and fail_slide[0]:
            fail_slide[0] = False
            raise OSError("synthetic crash after sliding gen 3 write")
        orig_write(path, payload, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_atomic_write_json", interrupt_slide)
        with pytest.raises(OSError, match="sliding gen 3"):
            admission.begin_outcome(KEY, expires_at=9000)
    assert recovery.archive_path_for_generation(tmp_path, 3).is_file()
    assert recovery.archive_path_for_generation(tmp_path, 1).is_file()

    # Retry completes sliding window [2, 3] and prunes superseded gen 1.
    assert admission.begin_outcome(KEY, expires_at=9000) == BatchDeferral(
        "native-admission-recovery-cooldown", 2440.,
    )
    assert not recovery.archive_path_for_generation(tmp_path, 1).exists()
    assert recovery.archive_path_for_generation(tmp_path, 2).is_file()
    assert recovery.archive_path_for_generation(tmp_path, 3).is_file()
    assert not recovery.archive_path_for_generation(tmp_path, 4).exists()
    doc4 = json.loads(store.path.read_bytes())
    assert doc4[VERSION_FIELD] == 3
    assert [g["generation"] for g in doc4[STATE_FIELD]["archived_generations"]] == [2, 3]
    r4 = doc4[STATE_FIELD]["recoveries"][0]
    for sel_p, rec in ((p2, r2), (p3, r3), (p4, r4)):
        assert recovery.read_recovery(
            store, recovery.RecoverySelection(KEY, sel_p, rec["recovery_id"], "retain-unknown"),
            expires_at=9000,
        ) == rec
    # Simulate a leftover superseded gen 1 file from an interrupted prune: reads succeed
    # and the next rotation cleans it up while sliding to [3, 4].
    recovery.archive_path_for_generation(tmp_path, 1).write_text("{}", encoding="utf-8")
    assert recovery.read_recovery(
        store, recovery.RecoverySelection(KEY, p3, r3["recovery_id"], "retain-unknown"),
        expires_at=9000,
    ) == r3
    clock[0] = 2440.
    p5 = admission.begin(KEY, expires_at=9000)
    assert p5 is not None
    clock[0] = 2740.
    assert admission.begin_outcome(KEY, expires_at=9000) == BatchDeferral(
        "native-admission-recovery-cooldown", 2800.,
    )
    assert not recovery.archive_path_for_generation(tmp_path, 1).exists()
    assert not recovery.archive_path_for_generation(tmp_path, 2).exists()
    assert recovery.archive_path_for_generation(tmp_path, 3).is_file()
    assert recovery.archive_path_for_generation(tmp_path, 4).is_file()
    doc5 = json.loads(store.path.read_bytes())
    assert [g["generation"] for g in doc5[STATE_FIELD]["archived_generations"]] == [3, 4]
    clock[0] = 2800.
    assert admission.allowed(KEY, query=True, expires_at=9000)

    # Tampering a committed generation inside the active sliding window [3, 4] still fails closed.
    gen3_path = recovery.archive_path_for_generation(tmp_path, 3)
    gen3_orig = gen3_path.read_bytes()
    gen3_path.write_bytes(gen3_orig + b" ")
    with pytest.raises(ValueError, match="digest mismatch"):
        recovery.read_recovery(
            store, recovery.RecoverySelection(KEY, p3, r3["recovery_id"], "retain-unknown"),
            expires_at=9000,
        )
    gen3_path.write_bytes(gen3_orig)


@pytest.mark.parametrize("bad", [True, False, 0, 59, 86_401, 60.0, "300"])
def test_replay_store_stale_pending_cooldown_validation(tmp_path: Path, bad: Any) -> None:
    with pytest.raises(ValueError, match="stale_pending_cooldown_seconds"):
        ReplayStore(
            tmp_path, "test", repository_cache=True, repository_continuing=True,
            github_snapshot_batches=True, stale_pending_cooldown_seconds=bad,
        )
    with pytest.raises(ValueError, match="selected snapshot batch persistence"):
        ReplayStore(
            tmp_path, "test", repository_cache=True, repository_continuing=True,
            github_snapshot_batches=False, stale_pending_cooldown_seconds=300,
        )


def test_stale_pending_recovery_adds_zero_extra_transactions_on_healthy_and_fenced_polls(
    tmp_path: Path,
) -> None:
    """Work-count guard: healthy, backoff, and pre-cooldown paths match disabled parity."""
    def run_workload(root: Path, *, cooldown: int | None) -> dict[str, int]:
        clock = [1000.]
        store = ReplayStore(
            root, "test", clock=lambda: clock[0], repository_cache=True,
            repository_continuing=True, github_snapshot_batches=True,
            stale_pending_cooldown_seconds=cooldown,
        )
        store.provision()
        tx_count = 0
        original_tx = store._review_transaction

        def counted_tx(*args: Any, **kwargs: Any) -> Any:
            nonlocal tx_count
            tx_count += 1
            return original_tx(*args, **kwargs)

        store._review_transaction = counted_tx  # type: ignore[method-assign]
        admission = BatchAdmission(store)
        counts: dict[str, int] = {}

        # Healthy poll: allowed + begin + finish.
        tx_count = 0
        assert admission.allowed_with_stale_check(KEY, query=False, expires_at=5000) == (True, False)
        op = admission.begin(KEY, expires_at=5000)
        assert op is not None
        admission.finish(KEY, op, None, expires_at=5000)
        counts["healthy"] = tx_count

        # Active secondary backoff poll.
        op = admission.begin(KEY, expires_at=5000)
        assert op is not None
        admission.finish(KEY, op, {
            "resource": "shared-secondary", "not_before": 1100., "reason": "secondary",
        }, expires_at=5000)
        tx_count = 0
        assert admission.allowed_with_stale_check(KEY, query=False, expires_at=5000) == (False, False)
        assert admission.begin(KEY, expires_at=5000) is None
        counts["backoff"] = tx_count

        # Pre-cooldown pending fence poll.
        clock[0] = 1100.
        pending = admission.begin(KEY, expires_at=5000)
        assert pending is not None
        clock[0] = 1399.
        tx_count = 0
        assert admission.allowed_with_stale_check(KEY, query=False, expires_at=5000) == (False, False)
        assert admission.begin(KEY, expires_at=5000) is None
        counts["pre_cooldown"] = tx_count

        # Past-cooldown in-place recovery inside begin(): single transaction!
        clock[0] = 1400.
        tx_count = 0
        assert admission.begin(KEY, expires_at=5000) is None
        counts["begin_past_cooldown"] = tx_count
        if cooldown is not None:
            doc = json.loads(store.path.read_bytes())
            assert doc[VERSION_FIELD] == 2
            assert len(doc[STATE_FIELD]["recoveries"]) == 1
            assert doc[STATE_FIELD]["scopes"][0]["pending"] is None
            assert doc[STATE_FIELD]["scopes"][0]["secondary_until"] == 1460.
        return counts

    disabled = run_workload(tmp_path / "disabled", cooldown=None)
    enabled = run_workload(tmp_path / "enabled", cooldown=300)
    assert enabled == disabled == {
        "healthy": 3, "backoff": 2, "pre_cooldown": 2, "begin_past_cooldown": 1,
    }


@pytest.mark.parametrize("failure", ["withdrawn", "expired", "backwards", "lock"])
def test_staged_begin_stale_recovery_cannot_replace_after_authority_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from single_instance_lease import OperationOwnershipError

    clock = [1000.]
    store = ReplayStore(
        tmp_path, "test", clock=lambda: clock[0], repository_cache=True,
        repository_continuing=True, github_snapshot_batches=True,
        stale_pending_cooldown_seconds=300,
    )
    store.provision()
    admission = BatchAdmission(store)
    pending = admission.begin(KEY, expires_at=EXPIRES)
    assert pending is not None
    clock[0] = 1300.
    before = store.path.read_bytes()
    fsync = os.fsync
    staged = withdrawn = False

    def interrupt_staging(descriptor: int) -> None:
        nonlocal staged, withdrawn
        fsync(descriptor)
        if staged:
            return
        staged = True
        if failure == "withdrawn":
            withdrawn = True
        elif failure == "expired":
            clock[0] = EXPIRES
        elif failure == "backwards":
            clock[0] = 1299.
        else:
            replacement = tmp_path / "replacement.lock"
            replacement.write_bytes(b"")
            replacement.replace(tmp_path / "watch-replay.lock")

    def checkpoint() -> None:
        if withdrawn:
            raise PermissionError("fixture caller withdrawn during staging")

    expected = {
        "withdrawn": PermissionError, "expired": ReplayCallerExpired,
        "backwards": ValueError, "lock": OperationOwnershipError,
    }
    monkeypatch.setattr(os, "fsync", interrupt_staging)
    with pytest.raises(expected[failure]):
        admission.begin(KEY, expires_at=EXPIRES, checkpoint=checkpoint)
    assert staged and store.path.read_bytes() == before
