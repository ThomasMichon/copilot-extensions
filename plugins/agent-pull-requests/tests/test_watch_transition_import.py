"""Guarded final-source import to isolated per-version state; never activate effects."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from single_instance_lease import SingleInstance
from update_driver.boot import ExecutionDomainEvidenceError

from agent_pull_requests import watch_private, watch_transition_import, watch_windows_sealing
from agent_pull_requests.watch_contract import PRSnapshot
from agent_pull_requests.watch_private import write_private
from agent_pull_requests.watch_registry import WatchKey, WatchRegistry
from agent_pull_requests.watch_storage import (
    WATCH_ENGINE_GENERATION,
    read_subscriptions_state,
    read_transition_phase,
    watch_state_paths,
)
from agent_pull_requests.watch_transition import read_preparation
from agent_pull_requests.watch_transition_import import qualify_boot_crossing
from agent_pull_requests.watch_writer import WatchWriter

pytestmark = pytest.mark.contract("agent_pull_requests.watch.writer_handoff")
Document = dict[str, Any]


def _evidence(
    domain: str = "11" * 16,
    boot: str = "windows:11111111-1111-4111-8111-111111111111",
) -> Document:
    return {
        "version": 1,
        "platform": "windows",
        "source": "windows-vm-generation-counter",
        "domain": domain,
        "boot": boot,
    }


def _writer(root: Path) -> WatchWriter:
    return WatchWriter(
        root=root, authorize=lambda _: None,
        fetch=lambda *_: pytest.fail("import must not fetch"),
        notify=lambda *_: pytest.fail("import must not notify"),
    )


def _setup_windows_sealed(
    root: Path, monkeypatch: pytest.MonkeyPatch, *,
    version: int = 2, legacy: bytes | None = b" [] \n",
) -> tuple[Document, tuple[int, int]]:
    paths = watch_state_paths(root)
    if legacy is not None:
        paths.legacy_subscriptions.write_bytes(legacy)
    paths.historical_lock.mkdir(mode=0o700)
    paths.retained_lock.write_bytes(b"original-lease")
    os.link(paths.retained_lock, paths.preparation_pin)
    orig_stat = paths.retained_lock.lstat()
    bar_stat = paths.historical_lock.lstat()
    original = (orig_stat.st_dev, orig_stat.st_ino)
    barrier = (bar_stat.st_dev, bar_stat.st_ino)
    binding: Document = {"kind": "legacy", "stateRoot": str(root)}
    v1_sealed: Document = {
        "schema": "agent-pull-requests.watch-state-transition",
        "version": 1,
        "phase": "sealed-legacy",
        "binding": binding,
        "lease": {"device": original[0], "inode": original[1]},
        "seal": {
            "backend": "windows-move-no-replace",
            "barrier": {"device": barrier[0], "inode": barrier[1]},
            "boot": None,
        },
    }
    journal: Document = (
        v1_sealed
        if version == 1
        else {
            **v1_sealed,
            "version": 2,
            "origin": v1_sealed,
            "controller": binding,
        }
    )
    write_private(paths.journal, journal, create_parent=False)
    monkeypatch.setattr(watch_transition_import, "_require_windows_import", lambda: None)
    monkeypatch.setattr(watch_transition_import, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_windows_sealing, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_private, "_windows_private", lambda *_a, **_k: None)
    return journal, original


def _sample_subscription() -> dict[str, Any]:
    registry = WatchRegistry()
    key = WatchKey(repo="owner/repo", number=42)
    registry.register(
        key, "sub-42", until=("merged",),
        notify={"argv": ["/usr/bin/true"], "timeout": 10},
        timeout=600.0, acknowledged=True,
    )
    registry.apply_snapshot(
        key,
        PRSnapshot(pr_state="open", merged=False, head_sha="a" * 40, checks_state="pending"),
    )
    registry.apply_snapshot(
        key,
        PRSnapshot(pr_state="closed", merged=True, head_sha="a" * 40, checks_state="success"),
    )
    dumped = registry.snapshot_state()
    assert len(dumped) == 1
    return dumped[0]


def test_qualify_boot_crossing_accepts_same_domain_different_boot() -> None:
    before, after = qualify_boot_crossing(
        _evidence(boot="windows:11111111-1111-4111-8111-111111111111"),
        _evidence(boot="windows:22222222-2222-4222-8222-222222222222"),
    )
    assert before.domain == after.domain and before.boot != after.boot


@pytest.mark.parametrize(
    ("sealed", "current", "match"),
    [
        (_evidence(), _evidence(), "unchanged"),
        (_evidence(domain="11" * 16), _evidence(domain="22" * 16), "differs"),
        (None, _evidence(), "invalid"),
        (_evidence(), None, "invalid"),
        (_evidence(domain="00" * 16), _evidence(domain="00" * 16), "invalid"),
        (_evidence(domain="ff" * 16), _evidence(domain="ff" * 16), "invalid"),
        ({**_evidence(), "platform": "linux"}, _evidence(), "invalid"),
        ({**_evidence(), "version": 2}, _evidence(), "invalid"),
    ],
)
def test_qualify_boot_crossing_refuses_invalid_same_boot_or_copied_domain(
    sealed: object, current: object, match: str,
) -> None:
    with pytest.raises(ExecutionDomainEvidenceError, match=match):
        qualify_boot_crossing(sealed, current)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX refusal check")
def test_posix_import_refuses_without_acquiring_writer_lock_or_creating_isolated_dir(
    tmp_path: Path,
) -> None:
    paths = watch_state_paths(tmp_path)
    legacy = b" [] \n"
    paths.legacy_subscriptions.write_bytes(legacy)
    owner = _writer(tmp_path)
    try:
        owner.adopt(timeout=2)
        owner.prepare_state_transition(timeout=2)
        if sys.platform.startswith("linux"):
            owner.seal_state_transition(timeout=2)
    finally:
        owner.close(timeout=2)
    prior_journal = paths.journal.read_bytes()
    importer = _writer(tmp_path)
    try:
        with pytest.raises(NotImplementedError, match="POSIX execution-domain"):
            importer.import_sealed_state_transition(timeout=2)
        assert not importer.writer_held
        assert not paths.writer_lock.exists()
        assert not paths.isolated_subscriptions.parent.exists()
        assert paths.journal.read_bytes() == prior_journal
        assert paths.legacy_subscriptions.read_bytes() == legacy
    finally:
        importer.close(timeout=2)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("populated", [False, True])
def test_import_sealed_publishes_isolated_v2_state_and_commits_active_without_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int, populated: bool,
) -> None:
    paths = watch_state_paths(tmp_path)
    entries = [_sample_subscription()] if populated else []
    legacy_bytes = (json.dumps(entries) + "\n").encode("utf-8") if populated else None
    journal, original = _setup_windows_sealed(
        tmp_path, monkeypatch, version=version, legacy=legacy_bytes,
    )
    acquisitions: list[Path] = []
    real_acquire = SingleInstance.acquire

    def observed(
        instance: SingleInstance, *, expected_file_identity: tuple[int, int] | None = None,
    ) -> None:
        acquisitions.append(instance.lock_path)
        real_acquire(instance, expected_file_identity=expected_file_identity)

    monkeypatch.setattr(SingleInstance, "acquire", observed)
    owner = _writer(tmp_path)
    try:
        result = owner.import_sealed_state_transition(timeout=3)
        assert acquisitions == [paths.writer_lock]
        assert result["version"] == 2 and result["phase"] == "active"
        expected_origin = journal if version == 1 else journal["origin"]
        assert result["origin"] == expected_origin
        assert result["binding"] == expected_origin["binding"]
        assert result["lease"] == {"device": original[0], "inode": original[1]}
        assert result["seal"] == journal["seal"]
        isolated_raw = paths.isolated_subscriptions.read_bytes()
        expected_source = b"" if legacy_bytes is None else legacy_bytes
        assert result["import"] == {
            "sourceDigest": hashlib.sha256(expected_source).hexdigest(),
            "sourceBytes": len(expected_source),
            "candidateDigest": hashlib.sha256(isolated_raw).hexdigest(),
            "engineGeneration": WATCH_ENGINE_GENERATION,
        }
        isolated = json.loads(isolated_raw)
        assert isolated == {
            "schema": "agent-pull-requests.watch-subscriptions",
            "version": 2,
            "activeStateVersion": 1,
            "engineGeneration": WATCH_ENGINE_GENERATION,
            "stateByVersion": {"1": {"subscriptions": entries}},
        }
        assert owner.writer_held and owner._lease.lock_path == paths.writer_lock
        assert not owner.read_ready and not owner.daemon.effects_enabled
        assert read_transition_phase(tmp_path) == "active"
        with pytest.raises(ValueError, match="guarded recovery"):
            read_subscriptions_state(tmp_path)
        with pytest.raises(PermissionError):
            read_preparation(tmp_path, expected_origin["binding"])
        with pytest.raises(RuntimeError, match="read-ready"):
            owner.activate(timeout=1)
        if legacy_bytes is None:
            assert not paths.legacy_subscriptions.exists()
        else:
            assert paths.legacy_subscriptions.read_bytes() == legacy_bytes
    finally:
        owner.close(timeout=3)


def test_interrupted_after_candidate_publish_reimports_final_legacy_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    _setup_windows_sealed(tmp_path, monkeypatch, version=2, legacy=b"[]\n")
    real_write = watch_transition_import.write_private

    def fail_active(path: Path, data: Document, **kwargs: Any) -> None:
        if path == paths.journal:
            raise OSError("controlled crash before active journal commit")
        real_write(path, data, **kwargs)

    first = _writer(tmp_path)
    try:
        with monkeypatch.context() as crashed:
            crashed.setattr(watch_transition_import, "write_private", fail_active)
            with pytest.raises(OSError, match="controlled crash"):
                first.import_sealed_state_transition(timeout=3)
    finally:
        first.close(timeout=3)

    # Candidate exists on disk, but journal is still sealed-legacy so candidate is staging only.
    assert paths.isolated_subscriptions.is_file()
    assert json.loads(paths.journal.read_bytes())["phase"] == "sealed-legacy"

    # Update final legacy bytes before retry; retry rebuilds from live legacy, not stale staging.
    updated = [_sample_subscription()]
    updated_bytes = (json.dumps(updated) + "\n").encode("utf-8")
    paths.legacy_subscriptions.write_bytes(updated_bytes)
    monkeypatch.setattr(watch_transition_import, "write_private", real_write)

    second = _writer(tmp_path)
    try:
        active = second.import_sealed_state_transition(timeout=3)
        assert active["phase"] == "active"
        isolated = json.loads(paths.isolated_subscriptions.read_bytes())
        assert isolated["stateByVersion"]["1"]["subscriptions"] == updated
        assert active["import"]["sourceDigest"] == hashlib.sha256(updated_bytes).hexdigest()
    finally:
        second.close(timeout=3)


def test_active_recovery_is_idempotent_and_never_reimports_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    initial = [_sample_subscription()]
    _setup_windows_sealed(
        tmp_path, monkeypatch, version=2, legacy=(json.dumps(initial) + "\n").encode("utf-8"),
    )
    first = _writer(tmp_path)
    try:
        committed = first.import_sealed_state_transition(timeout=3)
    finally:
        first.close(timeout=3)

    isolated_before = paths.isolated_subscriptions.read_bytes()
    journal_before = paths.journal.read_bytes()
    # Mutating legacy file after active commit must never trigger a second import.
    paths.legacy_subscriptions.write_bytes(b"[]\n")

    second = _writer(tmp_path)
    try:
        recovered = second.import_sealed_state_transition(timeout=3)
        assert recovered == committed
        assert paths.isolated_subscriptions.read_bytes() == isolated_before
        assert paths.journal.read_bytes() == journal_before
        assert second.writer_held and second._lease.lock_path == paths.writer_lock
    finally:
        second.close(timeout=3)


@pytest.mark.parametrize(
    "corruption",
    [
        "missing-isolated",
        "corrupt-isolated-json",
        "digest-mismatch",
        "higher-engine-generation",
        "extra-isolated-file",
        "symlink-isolated-dir",
    ],
)
def test_corrupt_active_state_refuses_without_falling_back_to_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corruption: str,
) -> None:
    paths = watch_state_paths(tmp_path)
    legacy = (json.dumps([_sample_subscription()]) + "\n").encode("utf-8")
    _setup_windows_sealed(tmp_path, monkeypatch, version=2, legacy=legacy)
    first = _writer(tmp_path)
    try:
        first.import_sealed_state_transition(timeout=3)
    finally:
        first.close(timeout=3)

    if corruption == "missing-isolated":
        paths.isolated_subscriptions.unlink()
    elif corruption == "corrupt-isolated-json":
        paths.isolated_subscriptions.write_bytes(b"{not-json")
    elif corruption == "digest-mismatch":
        doc = json.loads(paths.isolated_subscriptions.read_bytes())
        doc["stateByVersion"]["1"]["subscriptions"] = []
        paths.isolated_subscriptions.write_bytes(json.dumps(doc).encode("utf-8"))
    elif corruption == "higher-engine-generation":
        journal = json.loads(paths.journal.read_bytes())
        journal["import"]["engineGeneration"] = WATCH_ENGINE_GENERATION + 1
        write_private(paths.journal, journal, create_parent=False)
    elif corruption == "extra-isolated-file":
        (paths.isolated_subscriptions.parent / "unexpected.json").write_bytes(b"{}")
    elif corruption == "symlink-isolated-dir":
        target = tmp_path / "elsewhere"
        target.mkdir()
        paths.isolated_subscriptions.unlink()
        paths.isolated_subscriptions.parent.rmdir()
        paths.isolated_subscriptions.parent.symlink_to(target)

    journal_snapshot = paths.journal.read_bytes()
    second = _writer(tmp_path)
    try:
        with pytest.raises((PermissionError, ValueError)):
            second.import_sealed_state_transition(timeout=3)
        assert not second.writer_held
        assert paths.journal.read_bytes() == journal_snapshot
        assert paths.legacy_subscriptions.read_bytes() == legacy
        assert paths.historical_lock.is_dir()
    finally:
        second.close(timeout=3)


@pytest.mark.parametrize(
    "stage",
    ["candidate-legacy-changed", "commit-custody-lost", "commit-candidate-tampered"],
)
def test_final_write_guards_refuse_concurrent_mutation_or_lost_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    paths = watch_state_paths(tmp_path)
    _setup_windows_sealed(tmp_path, monkeypatch, version=2, legacy=b"[]\n")
    owner = _writer(tmp_path)
    real_write = watch_transition_import.write_private

    def raced_write(path: Path, data: Document, **kwargs: Any) -> None:
        if path == paths.isolated_subscriptions and stage == "candidate-legacy-changed":
            paths.legacy_subscriptions.write_bytes(b" [] \n")
        elif path == paths.journal and stage == "commit-custody-lost":
            owner._lease.release()
        elif path == paths.journal and stage == "commit-candidate-tampered":
            tampered = paths.isolated_subscriptions.read_bytes() + b" "
            paths.isolated_subscriptions.write_bytes(tampered)
        real_write(path, data, **kwargs)

    monkeypatch.setattr(watch_transition_import, "write_private", raced_write)
    try:
        with pytest.raises(PermissionError):
            owner.import_sealed_state_transition(timeout=3)
        assert json.loads(paths.journal.read_bytes())["phase"] == "sealed-legacy"
        assert not owner.read_ready and not owner.daemon.effects_enabled
    finally:
        owner.close(timeout=3)


def test_import_preserves_complete_v2_legacy_envelope_partitions_and_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    envelope: Document = {
        "schema": "agent-pull-requests.watch-subscriptions",
        "version": 2,
        "activeStateVersion": 1,
        "engineGeneration": WATCH_ENGINE_GENERATION,
        "envelopeExtension": {"retained": True},
        "stateByVersion": {
            "1": {
                "subscriptions": [_sample_subscription()],
                "partitionExtension": "keep-v1-ext",
            },
            "2": {
                "subscriptionsById": {"sub-99": {"cwd": "/retained/path"}},
                "pending": {"preserved": True},
            },
        },
    }
    legacy_bytes = (json.dumps(envelope) + "\n").encode("utf-8")
    _setup_windows_sealed(tmp_path, monkeypatch, version=2, legacy=legacy_bytes)
    owner = _writer(tmp_path)
    try:
        active = owner.import_sealed_state_transition(timeout=3)
        assert active["phase"] == "active"
        isolated = json.loads(paths.isolated_subscriptions.read_bytes())
        assert isolated == envelope
    finally:
        owner.close(timeout=3)


def test_abandoned_staging_tmp_reconciled_under_writer_lock_but_refused_when_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    entries = [_sample_subscription()]
    legacy = (json.dumps(entries) + "\n").encode("utf-8")
    _setup_windows_sealed(tmp_path, monkeypatch, version=2, legacy=legacy)

    # Simulate abrupt crash before replacement leaving a recognized staging temp file.
    paths.isolated_subscriptions.parent.mkdir(mode=0o700)
    abandoned = paths.isolated_subscriptions.parent / ".subscriptions.json.crashed123.tmp"
    abandoned.write_bytes(b"{partial")

    # Unknown files under sealed-legacy must still refuse before acquisition.
    unknown = paths.isolated_subscriptions.parent / "stray.json"
    unknown.write_bytes(b"{}")
    blocked = _writer(tmp_path)
    try:
        with pytest.raises(PermissionError, match="unexpected entries"):
            blocked.import_sealed_state_transition(timeout=3)
        assert not blocked.writer_held and abandoned.exists()
    finally:
        blocked.close(timeout=3)
    unknown.unlink()

    # With only the recognized abandoned staging file, retry cleans it under writer.lock.
    owner = _writer(tmp_path)
    try:
        active = owner.import_sealed_state_transition(timeout=3)
        assert active["phase"] == "active"
        assert not abandoned.exists()
        isolated_dir = paths.isolated_subscriptions.parent
        assert list(isolated_dir.iterdir()) == [paths.isolated_subscriptions]
        isolated = json.loads(paths.isolated_subscriptions.read_bytes())
        assert isolated["stateByVersion"]["1"]["subscriptions"] == entries
    finally:
        owner.close(timeout=3)

    # Once active is committed, even a recognized staging temp file must refuse recovery.
    abandoned.write_bytes(b"{stray-after-active")
    reader = _writer(tmp_path)
    try:
        with pytest.raises(PermissionError, match="unexpected entries"):
            reader.import_sealed_state_transition(timeout=3)
        assert not reader.writer_held
    finally:
        reader.close(timeout=3)


def test_candidate_publishes_via_durable_write_private_before_active_journal_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    _setup_windows_sealed(tmp_path, monkeypatch, version=2, legacy=b"[]\n")
    events: list[tuple[str, str]] = []
    real_write = watch_transition_import.write_private
    real_confirm = watch_transition_import.confirm_private

    def tracked_write(path: Path, data: Document, **kwargs: Any) -> None:
        events.append(("write", path.name))
        real_write(path, data, **kwargs)

    def tracked_confirm(path: Path) -> None:
        events.append(("confirm", path.name))
        real_confirm(path)

    # First exercise durable candidate publication failure: journal must stay sealed-legacy.
    def fail_candidate(path: Path, data: Document, **kwargs: Any) -> None:
        if path == paths.isolated_subscriptions:
            raise OSError("controlled durable candidate write failure")
        real_write(path, data, **kwargs)

    failed = _writer(tmp_path)
    try:
        with monkeypatch.context() as broken:
            broken.setattr(watch_transition_import, "write_private", fail_candidate)
            with pytest.raises(OSError, match="controlled durable candidate write failure"):
                failed.import_sealed_state_transition(timeout=3)
        assert json.loads(paths.journal.read_bytes())["phase"] == "sealed-legacy"
        assert not paths.isolated_subscriptions.exists()
    finally:
        failed.close(timeout=3)

    # Next verify exact durability ordering: candidate write + confirm before journal commit.
    monkeypatch.setattr(watch_transition_import, "write_private", tracked_write)
    monkeypatch.setattr(watch_transition_import, "confirm_private", tracked_confirm)
    owner = _writer(tmp_path)
    try:
        active = owner.import_sealed_state_transition(timeout=3)
        assert active["phase"] == "active"
        assert events == [
            ("write", paths.isolated_subscriptions.name),
            ("confirm", paths.isolated_subscriptions.name),
            ("write", paths.journal.name),
        ]
    finally:
        owner.close(timeout=3)


def test_oversized_active_journal_refuses_before_creating_isolated_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    _setup_windows_sealed(tmp_path, monkeypatch, version=2, legacy=b"[]\n")
    monkeypatch.setattr(watch_transition_import, "_MAX_METADATA_BYTES", 64)
    owner = _writer(tmp_path)
    try:
        with pytest.raises(ValueError, match="bounded size"):
            owner.import_sealed_state_transition(timeout=3)
        assert not owner.writer_held
        assert not paths.isolated_subscriptions.parent.exists()
    finally:
        owner.close(timeout=3)


@pytest.mark.parametrize(
    ("boundary", "loss"),
    [
        ("candidate", "authority"),
        ("candidate", "custody"),
        ("commit", "authority"),
        ("commit", "custody"),
    ],
)
def test_final_guards_recheck_admission_and_custody_after_source_and_candidate_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str, loss: str,
) -> None:
    paths = watch_state_paths(tmp_path)
    _setup_windows_sealed(tmp_path, monkeypatch, version=2, legacy=b"[]\n")
    owner = _writer(tmp_path)
    real_legacy = watch_transition_import._read_final_legacy
    real_inspect = watch_transition_import._inspect_isolated_dir
    legacy_calls = 0

    def revoke() -> None:
        if loss == "authority":
            def deny(_operation: str) -> None:
                raise PermissionError("authority revoked during final read")

            owner.authorize = deny
        else:
            owner._lease.release()

    def racing_legacy(target_paths: Any) -> Any:
        nonlocal legacy_calls
        legacy_calls += 1
        result = real_legacy(target_paths)
        # Call 1 is initial read; call 2 is inside before_candidate_replace.
        if boundary == "candidate" and legacy_calls == 2:
            revoke()
        return result

    def racing_inspect(target_paths: Any, **kwargs: Any) -> Any:
        result = real_inspect(target_paths, **kwargs)
        # Active commit inspects with require_present=True after candidate write.
        if boundary == "commit" and kwargs.get("require_present") and legacy_calls == 3:
            revoke()
        return result

    monkeypatch.setattr(watch_transition_import, "_read_final_legacy", racing_legacy)
    monkeypatch.setattr(watch_transition_import, "_inspect_isolated_dir", racing_inspect)
    try:
        with pytest.raises(PermissionError):
            owner.import_sealed_state_transition(timeout=3)
        assert json.loads(paths.journal.read_bytes())["phase"] == "sealed-legacy"
        if boundary == "candidate":
            assert not paths.isolated_subscriptions.exists()
        assert not owner.read_ready and not owner.daemon.effects_enabled
    finally:
        owner.close(timeout=3)


def test_empty_unprotected_isolated_dir_recovers_while_nonempty_unprotected_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    _setup_windows_sealed(tmp_path, monkeypatch, version=2, legacy=b"[]\n")

    # Simulate interruption right after mkdir() before directory protection completes.
    isolated_dir = paths.isolated_subscriptions.parent
    isolated_dir.mkdir(mode=0o755)
    windows_protected = False
    if sys.platform == "win32":
        def modeled_dacl(path: Path, *, protect: bool) -> None:
            nonlocal windows_protected
            if path != isolated_dir:
                return
            if protect:
                windows_protected = True
            elif not windows_protected:
                raise PermissionError("watch isolated directory is not owner-private")

        monkeypatch.setattr(watch_transition_import, "_windows_private", modeled_dacl)
    else:
        isolated_dir.chmod(0o755)

    # Non-empty unprotected directory must refuse before acquiring writer.lock.
    stray = isolated_dir / "subscriptions.json"
    stray.write_bytes(b"{}")
    blocked = _writer(tmp_path)
    try:
        with pytest.raises(PermissionError, match="owner-private"):
            blocked.import_sealed_state_transition(timeout=3)
        assert not blocked.writer_held
    finally:
        blocked.close(timeout=3)
    stray.unlink()

    # Empty unprotected directory is re-protected under writer.lock and completes import.
    owner = _writer(tmp_path)
    try:
        active = owner.import_sealed_state_transition(timeout=3)
        assert active["phase"] == "active"
        if sys.platform == "win32":
            assert windows_protected
        else:
            assert (isolated_dir.lstat().st_mode & 0o777) == 0o700
        assert paths.isolated_subscriptions.is_file()
    finally:
        owner.close(timeout=3)


def test_sealed_origin_requires_seal_while_prepared_origin_may_omit_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    journal, _ = _setup_windows_sealed(tmp_path, monkeypatch, version=2, legacy=b"[]\n")

    # Malformed sealed-legacy origin missing its seal must refuse before acquisition.
    bad_origin = {key: val for key, val in journal["origin"].items() if key != "seal"}
    write_private(paths.journal, {**journal, "origin": bad_origin}, create_parent=False)
    blocked = _writer(tmp_path)
    try:
        with pytest.raises(PermissionError, match="missing its seal"):
            blocked.import_sealed_state_transition(timeout=3)
        assert not blocked.writer_held
        assert not paths.isolated_subscriptions.parent.exists()
    finally:
        blocked.close(timeout=3)

    # Prepared origin without a seal remains valid when outer seal is installed.
    prepared_origin = {**bad_origin, "phase": "prepared"}
    write_private(paths.journal, {**journal, "origin": prepared_origin}, create_parent=False)
    owner = _writer(tmp_path)
    try:
        active = owner.import_sealed_state_transition(timeout=3)
        assert active["phase"] == "active"
        assert active["origin"] == prepared_origin
    finally:
        owner.close(timeout=3)
