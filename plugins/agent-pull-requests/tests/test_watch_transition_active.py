"""Active isolated-authority reader/writer adoption under the existing native writer."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from single_instance_lease import AlreadyRunningError, SingleInstance

from agent_pull_requests import (
    watch_private,
    watch_transition_active,
    watch_transition_import,
    watch_windows_sealing,
)
from agent_pull_requests.watch_contract import MERGED, PRSnapshot
from agent_pull_requests.watch_private import write_private
from agent_pull_requests.watch_registry import WatchKey, WatchRegistry
from agent_pull_requests.watch_storage import (
    WATCH_ENGINE_GENERATION,
    StateWriteRefused,
    read_subscriptions_state,
    watch_state_paths,
    write_subscriptions_state,
)
from agent_pull_requests.watch_writer import WatchWriter

pytestmark = pytest.mark.contract("agent_pull_requests.watch.writer_handoff")
Document = dict[str, Any]


def _writer(root: Path, *, authorize: Any = None) -> WatchWriter:
    return WatchWriter(
        root=root,
        authorize=authorize or (lambda _: None),
        fetch=lambda *_: PRSnapshot(pr_state="open"),
        notify=lambda *_: 0,
        poll_interval=0.05,
    )


def _registration(identity: str = "sub-1", number: int = 10) -> dict[str, Any]:
    return {
        "repo": "example/project",
        "number": number,
        "subscriber_id": identity,
        "until": [MERGED],
        "notify": {},
    }


def _sample_subscription(identity: str = "imported-42") -> dict[str, Any]:
    registry = WatchRegistry()
    key = WatchKey(repo="owner/repo", number=42)
    registry.register(
        key, identity, until=(MERGED,),
        notify={"argv": ["/usr/bin/true"], "timeout": 10},
        timeout=600.0, acknowledged=True,
    )
    dumped = registry.snapshot_state()
    assert len(dumped) == 1
    return dumped[0]


def _patch_windows_primitives(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watch_transition_import, "_require_windows_import", lambda: None)
    monkeypatch.setattr(watch_transition_active, "_require_windows_active", lambda: None)
    monkeypatch.setattr(watch_transition_import, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_transition_active, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_windows_sealing, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_private, "_windows_private", lambda *_a, **_k: None)


def _commit_active_root(
    root: Path, monkeypatch: pytest.MonkeyPatch, *,
    legacy_doc: object = None,
) -> Document:
    paths = watch_state_paths(root)
    if legacy_doc is not None:
        paths.legacy_subscriptions.write_bytes((json.dumps(legacy_doc) + "\n").encode("utf-8"))
    paths.historical_lock.mkdir(mode=0o700)
    paths.retained_lock.write_bytes(b"original-lease")
    os.link(paths.retained_lock, paths.preparation_pin)
    orig_stat = paths.retained_lock.lstat()
    bar_stat = paths.historical_lock.lstat()
    binding: Document = {"kind": "legacy", "stateRoot": str(root)}
    v1_sealed: Document = {
        "schema": "agent-pull-requests.watch-state-transition",
        "version": 1,
        "phase": "sealed-legacy",
        "binding": binding,
        "lease": {"device": orig_stat.st_dev, "inode": orig_stat.st_ino},
        "seal": {
            "backend": "windows-move-no-replace",
            "barrier": {"device": bar_stat.st_dev, "inode": bar_stat.st_ino},
            "boot": None,
        },
    }
    journal: Document = {
        **v1_sealed,
        "version": 2,
        "origin": v1_sealed,
        "controller": binding,
    }
    write_private(paths.journal, journal, create_parent=False)
    _patch_windows_primitives(monkeypatch)
    importer = _writer(root)
    try:
        return importer.import_sealed_state_transition(timeout=3)
    finally:
        importer.close(timeout=3)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX refusal check")
def test_posix_active_adoption_refuses_before_acquiring_writer_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    _commit_active_root(tmp_path, monkeypatch, legacy_doc=[_sample_subscription()])
    # Restore real POSIX refusal gate for active adoption.
    monkeypatch.undo()
    owner = _writer(tmp_path)
    try:
        with pytest.raises(NotImplementedError, match="POSIX execution-domain"):
            owner.adopt_active_state_transition(timeout=2)
        assert not owner.writer_held
        assert not owner.read_ready
        assert not owner.daemon.effects_enabled
        assert paths.isolated_subscriptions.is_file()
    finally:
        owner.close(timeout=2)


def test_same_writer_import_then_adopt_and_activate_mutates_only_isolated_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    initial = _sample_subscription("imported-1")
    legacy_bytes = (json.dumps([initial]) + "\n").encode("utf-8")
    paths.legacy_subscriptions.write_bytes(legacy_bytes)
    paths.historical_lock.mkdir(mode=0o700)
    paths.retained_lock.write_bytes(b"original-lease")
    os.link(paths.retained_lock, paths.preparation_pin)
    orig_stat = paths.retained_lock.lstat()
    bar_stat = paths.historical_lock.lstat()
    binding: Document = {"kind": "legacy", "stateRoot": str(tmp_path)}
    v1_sealed: Document = {
        "schema": "agent-pull-requests.watch-state-transition",
        "version": 1,
        "phase": "sealed-legacy",
        "binding": binding,
        "lease": {"device": orig_stat.st_dev, "inode": orig_stat.st_ino},
        "seal": {
            "backend": "windows-move-no-replace",
            "barrier": {"device": bar_stat.st_dev, "inode": bar_stat.st_ino},
            "boot": None,
        },
    }
    write_private(
        paths.journal,
        {**v1_sealed, "version": 2, "origin": v1_sealed, "controller": binding},
        create_parent=False,
    )
    _patch_windows_primitives(monkeypatch)

    owner = _writer(tmp_path)
    try:
        owner.import_sealed_state_transition(timeout=3)
        assert owner.writer_held and not owner.read_ready
        active_journal = owner.adopt_active_state_transition(timeout=3)
        assert active_journal["phase"] == "active"
        assert owner.writer_held and owner._lease.lock_path == paths.writer_lock
        assert owner.read_ready and not owner.daemon.effects_enabled
        assert owner.compute("status", {})["subscribers"] == {"owner/repo#42": ["imported-1"]}
        assert owner.compute("register", _registration("blocked"))["retryable"] is True

        owner.activate(timeout=3)
        assert owner.daemon.effects_enabled
        assert owner.compute("register", _registration("live-1"))["registered"] is True
        isolated = json.loads(paths.isolated_subscriptions.read_bytes())
        assert {e["subscriber_id"] for e in isolated["stateByVersion"]["1"]["subscriptions"]} == {
            "imported-1", "live-1",
        }
        assert paths.legacy_subscriptions.read_bytes() == legacy_bytes
    finally:
        owner.close(timeout=3)

    # Corrupting or deleting legacy file after active commit must never affect cold adoption.
    paths.legacy_subscriptions.write_bytes(b"{corrupt-legacy-ignored")
    cold = _writer(tmp_path)
    try:
        cold.adopt_active_state_transition(timeout=3)
        assert cold.compute("status", {})["subscribers"] == {
            "owner/repo#42": ["imported-1"],
            "example/project#10": ["live-1"],
        }
        # Ordinary legacy entry points must still refuse an active root.
        with pytest.raises(ValueError, match="guarded recovery"):
            read_subscriptions_state(tmp_path)
        with pytest.raises(StateWriteRefused, match="guarded recovery"):
            write_subscriptions_state([], tmp_path)
    finally:
        cold.close(timeout=3)


def test_active_writes_preserve_envelope_partitions_and_extensions_even_when_emptied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    envelope: Document = {
        "schema": "agent-pull-requests.watch-subscriptions",
        "version": 2,
        "activeStateVersion": 1,
        "engineGeneration": WATCH_ENGINE_GENERATION,
        "envelopeExtension": {"retained": "top-level"},
        "stateByVersion": {
            "1": {
                "subscriptions": [_sample_subscription("keep-first")],
                "partitionExtension": "keep-v1-ext",
            },
            "2": {
                "subscriptionsById": {"sub-99": {"cwd": "/retained/path"}},
                "pending": {"preserved": True},
            },
        },
    }
    _commit_active_root(tmp_path, monkeypatch, legacy_doc=envelope)

    owner = _writer(tmp_path)
    try:
        owner.adopt_active_state_transition(timeout=3)
        owner.activate(timeout=3)
        assert owner.compute("register", _registration("added-2", number=7))["registered"] is True
        after_add = json.loads(paths.isolated_subscriptions.read_bytes())
        assert after_add["envelopeExtension"] == {"retained": "top-level"}
        assert after_add["stateByVersion"]["1"]["partitionExtension"] == "keep-v1-ext"
        assert after_add["stateByVersion"]["2"] == envelope["stateByVersion"]["2"]
        assert {e["subscriber_id"] for e in after_add["stateByVersion"]["1"]["subscriptions"]} == {
            "keep-first", "added-2",
        }

        # Emptying all subscriptions must retain the v2 envelope, extensions, and generation.
        assert owner.compute(
            "unregister", {"repo": "owner/repo", "number": 42, "subscriber_id": "keep-first"},
        )["unregistered"] is True
        assert owner.compute(
            "unregister", {"repo": "example/project", "number": 7, "subscriber_id": "added-2"},
        )["unregistered"] is True
        after_empty = json.loads(paths.isolated_subscriptions.read_bytes())
        expected_empty = json.loads(json.dumps(envelope))
        expected_empty["stateByVersion"]["1"]["subscriptions"] = []
        assert after_empty == expected_empty
    finally:
        owner.close(timeout=3)


def test_active_handoff_and_resume_enforce_writer_lock_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    _commit_active_root(tmp_path, monkeypatch, legacy_doc=[])
    old, new = _writer(tmp_path), _writer(tmp_path)
    try:
        old.adopt_active_state_transition(timeout=3)
        old.activate(timeout=3)
        assert old.compute("register", _registration("from-old"))["registered"] is True

        # Competing active writer must fail with AlreadyRunningError while old holds writer.lock.
        with pytest.raises(AlreadyRunningError):
            new.adopt_active_state_transition(timeout=2)
        assert not new.writer_held and not new.read_ready

        # Ordinary legacy adopt must also refuse an active root.
        legacy_attempt = _writer(tmp_path)
        try:
            with pytest.raises(ValueError, match="guarded recovery"):
                legacy_attempt.adopt(timeout=2)
            assert not legacy_attempt.writer_held
        finally:
            legacy_attempt.close(timeout=2)

        old.drain_and_release(timeout=3)
        assert not old.writer_held and not old.read_ready

        new.adopt_active_state_transition(timeout=3)
        assert new.writer_held and new._lease.lock_path == paths.writer_lock
        assert new.read_ready and not new.daemon.effects_enabled
        assert new.compute("status", {})["subscribers"] == {"example/project#10": ["from-old"]}
        new.activate(timeout=3)
        assert new.compute("unregister", _registration("from-old"))["unregistered"] is True
        assert new.compute("register", _registration("from-new"))["registered"] is True

        # Drained predecessor cannot resume while successor holds writer.lock.
        with pytest.raises(AlreadyRunningError):
            old.resume(timeout=2)
        assert not old.writer_held

        new.close(timeout=3)
        old.resume(timeout=3)
        assert old.writer_held and old.read_ready and old.daemon.effects_enabled
        assert old.compute("status", {})["subscribers"] == {"example/project#10": ["from-new"]}
    finally:
        new.close(timeout=3)
        old.close(timeout=3)


@pytest.mark.parametrize(
    "fault",
    [
        "phase-sealed-legacy",
        "higher-isolated-generation",
        "higher-import-generation",
        "lowered-isolated-generation",
        "bare-list-isolated",
        "missing-isolated",
        "corrupt-isolated-json",
        "stray-file",
        "symlink-isolated-dir",
        "world-readable-isolated",
    ],
)
def test_corrupt_or_incompatible_active_root_refuses_before_acquiring_writer_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    paths = watch_state_paths(tmp_path)
    legacy = (json.dumps([_sample_subscription()]) + "\n").encode("utf-8")
    _commit_active_root(tmp_path, monkeypatch, legacy_doc=[_sample_subscription()])
    paths.legacy_subscriptions.write_bytes(legacy)

    if fault == "phase-sealed-legacy":
        j = json.loads(paths.journal.read_bytes())
        j["phase"] = "sealed-legacy"
        j.pop("import", None)
        write_private(paths.journal, j, create_parent=False)
    elif fault == "higher-isolated-generation":
        doc = json.loads(paths.isolated_subscriptions.read_bytes())
        doc["engineGeneration"] = WATCH_ENGINE_GENERATION + 1
        write_private(paths.isolated_subscriptions, doc, create_parent=False)
    elif fault == "higher-import-generation":
        j = json.loads(paths.journal.read_bytes())
        j["import"]["engineGeneration"] = WATCH_ENGINE_GENERATION + 1
        write_private(paths.journal, j, create_parent=False)
    elif fault == "lowered-isolated-generation":
        monkeypatch.setattr(watch_transition_active, "_validate_import_metadata", lambda v: v)
        j = json.loads(paths.journal.read_bytes())
        j["import"]["engineGeneration"] = WATCH_ENGINE_GENERATION + 1
        write_private(paths.journal, j, create_parent=False)
    elif fault == "bare-list-isolated":
        paths.isolated_subscriptions.write_bytes(b"[]\n")
        if sys.platform != "win32":
            paths.isolated_subscriptions.chmod(0o600)
    elif fault == "missing-isolated":
        paths.isolated_subscriptions.unlink()
    elif fault == "corrupt-isolated-json":
        paths.isolated_subscriptions.write_bytes(b"{broken")
        if sys.platform != "win32":
            paths.isolated_subscriptions.chmod(0o600)
    elif fault == "stray-file":
        (paths.isolated_subscriptions.parent / "extra.json").write_bytes(b"{}")
    elif fault == "symlink-isolated-dir":
        target = tmp_path / "other"
        target.mkdir()
        paths.isolated_subscriptions.unlink()
        paths.isolated_subscriptions.parent.rmdir()
        paths.isolated_subscriptions.parent.symlink_to(target)
    elif fault == "world-readable-isolated":
        if sys.platform == "win32":
            pytest.skip("POSIX permission mode check")
        paths.isolated_subscriptions.chmod(0o644)

    journal_before = paths.journal.read_bytes()
    owner = _writer(tmp_path)
    try:
        with pytest.raises((PermissionError, ValueError)):
            owner.adopt_active_state_transition(timeout=2)
        assert not owner.writer_held
        assert not owner.read_ready
        assert not owner.daemon.effects_enabled
        assert paths.journal.read_bytes() == journal_before
        assert paths.legacy_subscriptions.read_bytes() == legacy
        assert paths.historical_lock.is_dir()
    finally:
        owner.close(timeout=2)


@pytest.mark.parametrize(
    "race", ["concurrent-partition-change", "lost-custody", "journal-tampered"],
)
def test_active_final_write_guard_refuses_and_fences_without_clobbering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race: str,
) -> None:
    paths = watch_state_paths(tmp_path)
    envelope: Document = {
        "schema": "agent-pull-requests.watch-subscriptions",
        "version": 2,
        "activeStateVersion": 1,
        "engineGeneration": WATCH_ENGINE_GENERATION,
        "stateByVersion": {
            "1": {"subscriptions": []},
            "2": {"opaque": ["initial"]},
        },
    }
    _commit_active_root(tmp_path, monkeypatch, legacy_doc=envelope)

    owner = _writer(tmp_path)
    real_write = watch_transition_active.write_private
    expected_disk: list[bytes] = []

    def raced_write(path: Path, doc: Document, **kwargs: Any) -> None:
        if path == paths.isolated_subscriptions:
            if race == "concurrent-partition-change":
                updated = json.loads(paths.isolated_subscriptions.read_bytes())
                updated["stateByVersion"]["2"]["opaque"].append("newer-partition")
                real_write(paths.isolated_subscriptions, updated, create_parent=False)
                expected_disk.append(paths.isolated_subscriptions.read_bytes())
            elif race == "lost-custody":
                expected_disk.append(paths.isolated_subscriptions.read_bytes())
                owner._lease.release()
            elif race == "journal-tampered":
                expected_disk.append(paths.isolated_subscriptions.read_bytes())
                j = json.loads(paths.journal.read_bytes())
                j["controller"] = {"kind": "legacy", "stateRoot": str(tmp_path)}
                # Alter JSON formatting/bytes to simulate post-adoption tampering.
                raw_tampered = (json.dumps(j, indent=2) + "\n").encode("utf-8")
                paths.journal.write_bytes(raw_tampered)
                if sys.platform != "win32":
                    paths.journal.chmod(0o600)
        real_write(path, doc, **kwargs)

    try:
        owner.adopt_active_state_transition(timeout=3)
        owner.activate(timeout=3)
        monkeypatch.setattr(watch_transition_active, "write_private", raced_write)
        with pytest.raises((StateWriteRefused, PermissionError)):
            owner.compute("register", _registration("raced"))
        assert paths.isolated_subscriptions.read_bytes() == expected_disk[0]
        assert not owner.read_ready
        assert not owner.daemon.effects_enabled
        assert owner.compute("status", {})["subscribers"] == {}
        assert owner.compute("health", {})["persistence_error"] == "state_write_failed"
    finally:
        owner.close(timeout=3)


def test_write_private_post_publication_require_private_failure_is_uncertain_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests.watch_storage import StateCommitUncertain

    path = tmp_path / "custody.json"
    write_private(path, {"revision": 1})
    real_require = watch_private.require_private
    calls = 0

    def fail_post_publish(target: Path) -> None:
        nonlocal calls
        calls += 1
        # Call 1 checks destination; call 2 checks temp file; call 3 is post-replace.
        if target == path and calls == 3:
            raise PermissionError("post-publication stat/ACL verification failed")
        real_require(target)

    monkeypatch.setattr(watch_private, "require_private", fail_post_publish)
    with pytest.raises(StateCommitUncertain, match="post-publication"):
        write_private(path, {"revision": 2})
    assert json.loads(path.read_text()) == {"revision": 2}


def test_windows_replace_post_flush_uncertain_commit_translates_for_register_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zdd.routing_persistence import PublicationCommitUncertain

    from agent_pull_requests.watch_storage import StateCommitUncertain

    # Direct write_private translation on simulated Windows ReplaceFileW + post-flush failure.
    direct = tmp_path / "direct.json"
    write_private(direct, {"revision": 1})

    def simulated_replace_flush_failure(source: Path, target: Path) -> None:
        os.replace(source, target)
        raise PublicationCommitUncertain("routing replacement visible but durability unconfirmed")

    with monkeypatch.context() as patched:
        patched.setattr(sys, "platform", "win32")
        patched.setattr(watch_private, "_windows_private", lambda *_a, **_k: None)
        patched.setattr(watch_private, "windows_replace", simulated_replace_flush_failure)
        with pytest.raises(StateCommitUncertain, match="durability is uncertain"):
            write_private(direct, {"revision": 2})
    assert json.loads(direct.read_text()) == {"revision": 2}

    # End-to-end active WatchWriter register and unregister report ambiguous outcomes.
    paths = watch_state_paths(tmp_path)
    _commit_active_root(tmp_path, monkeypatch, legacy_doc=[])
    real_write = watch_transition_active.write_private

    def uncertain_publish(path: Path, doc: Document, **kwargs: Any) -> None:
        real_write(path, doc, **kwargs)
        if path == paths.isolated_subscriptions:
            raise PublicationCommitUncertain("post-replace flush failed")

    first = _writer(tmp_path)
    try:
        first.adopt_active_state_transition(timeout=3)
        first.activate(timeout=3)
        with monkeypatch.context() as patched:
            patched.setattr(watch_transition_active, "write_private", uncertain_publish)
            reply = first.compute("register", _registration("flush-ambiguous"))
        assert reply["ambiguous_registration"] is True
        assert not first.read_ready and not first.daemon.effects_enabled
        subs = json.loads(paths.isolated_subscriptions.read_bytes())["stateByVersion"]["1"]
        assert subs["subscriptions"][0]["subscriber_id"] == "flush-ambiguous"
    finally:
        first.close(timeout=3)

    second = _writer(tmp_path)
    try:
        second.adopt_active_state_transition(timeout=3)
        second.activate(timeout=3)
        with monkeypatch.context() as patched:
            patched.setattr(watch_transition_active, "write_private", uncertain_publish)
            cancel = second.compute("unregister", _registration("flush-ambiguous"))
        assert cancel["ambiguous_cancellation"] is True
        assert not second.read_ready and not second.daemon.effects_enabled
        subs = json.loads(paths.isolated_subscriptions.read_bytes())["stateByVersion"]["1"]
        assert subs["subscriptions"] == []
    finally:
        second.close(timeout=3)


def test_active_post_publication_require_private_failure_reports_ambiguous_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    _commit_active_root(tmp_path, monkeypatch, legacy_doc=[])
    real_require = watch_private.require_private

    def fail_on_post_publish_write() -> Any:
        calls = 0

        def check(target: Path) -> None:
            nonlocal calls
            if target == paths.isolated_subscriptions:
                calls += 1
                # Call 1 is pre-publication check on existing destination; call 2 is post-replace.
                if calls == 2:
                    raise PermissionError("simulated post-replace verification error")
            real_require(target)

        return check

    owner = _writer(tmp_path)
    try:
        owner.adopt_active_state_transition(timeout=3)
        owner.activate(timeout=3)
        with monkeypatch.context() as patched:
            patched.setattr(watch_private, "require_private", fail_on_post_publish_write())
            reply = owner.compute("register", _registration("ambiguous-sub"))
        assert reply["ambiguous_registration"] is True
        assert not owner.read_ready
        assert not owner.daemon.effects_enabled
        on_disk = json.loads(paths.isolated_subscriptions.read_bytes())
        subs = on_disk["stateByVersion"]["1"]["subscriptions"]
        assert subs[0]["subscriber_id"] == "ambiguous-sub"
    finally:
        owner.close(timeout=3)

    # Same real post-publication failure during cancellation must report ambiguous_cancellation.
    second = _writer(tmp_path)
    try:
        second.adopt_active_state_transition(timeout=3)
        second.activate(timeout=3)
        with monkeypatch.context() as patched:
            patched.setattr(watch_private, "require_private", fail_on_post_publish_write())
            cancel_reply = second.compute("unregister", _registration("ambiguous-sub"))
        assert cancel_reply["ambiguous_cancellation"] is True
        assert not second.read_ready
        assert not second.daemon.effects_enabled
        on_disk = json.loads(paths.isolated_subscriptions.read_bytes())
        assert on_disk["stateByVersion"]["1"]["subscriptions"] == []
    finally:
        second.close(timeout=3)


def test_active_adoption_reconciles_abandoned_write_staging_tmp_under_writer_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    _commit_active_root(tmp_path, monkeypatch, legacy_doc=[_sample_subscription("committed-1")])

    # Simulate an abrupt crash during write_private after creating a staging temp file.
    abandoned = paths.isolated_subscriptions.parent / ".subscriptions.json.crashed99.tmp"
    abandoned.write_bytes(b'{"corrupt_staging": true')
    if sys.platform != "win32":
        abandoned.chmod(0o600)

    # An unknown stray file beside the staging temp still refuses before acquiring writer.lock.
    stray = paths.isolated_subscriptions.parent / "unknown.json"
    stray.write_bytes(b"{}")
    blocked = _writer(tmp_path)
    try:
        with pytest.raises(PermissionError, match="unexpected entries"):
            blocked.adopt_active_state_transition(timeout=2)
        assert not blocked.writer_held
        assert abandoned.exists()
    finally:
        blocked.close(timeout=2)
    stray.unlink()

    # With only recognized abandoned staging files, adoption reconciles under writer.lock
    # and loads solely the committed subscriptions.json authority.
    recovered = _writer(tmp_path)
    try:
        recovered.adopt_active_state_transition(timeout=3)
        assert recovered.writer_held and recovered.read_ready
        assert not abandoned.exists()
        assert list(paths.isolated_subscriptions.parent.iterdir()) == [
            paths.isolated_subscriptions,
        ]
        assert recovered.compute("status", {})["subscribers"] == {
            "owner/repo#42": ["committed-1"],
        }
        recovered.activate(timeout=3)
        assert recovered.compute("register", _registration("after-recovery"))["registered"] is True
    finally:
        recovered.close(timeout=3)


def test_active_writes_reuse_adopted_topology_with_zero_directory_scans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    _commit_active_root(tmp_path, monkeypatch, legacy_doc=[])
    owner = _writer(tmp_path)
    try:
        owner.adopt_active_state_transition(timeout=3)
        owner.activate(timeout=3)

        iterdir_calls = 0
        validate_root_calls = 0
        dir_acl_calls = 0
        real_iterdir = Path.iterdir
        real_validate = watch_transition_active._validate_active_root
        real_win_priv = watch_transition_active._windows_private

        def counted_iterdir(self: Path) -> Any:
            nonlocal iterdir_calls
            iterdir_calls += 1
            return real_iterdir(self)

        def counted_validate(*args: Any, **kwargs: Any) -> Any:
            nonlocal validate_root_calls
            validate_root_calls += 1
            return real_validate(*args, **kwargs)

        def counted_win_priv(*args: Any, **kwargs: Any) -> Any:
            nonlocal dir_acl_calls
            dir_acl_calls += 1
            return real_win_priv(*args, **kwargs)

        monkeypatch.setattr(Path, "iterdir", counted_iterdir)
        monkeypatch.setattr(watch_transition_active, "_validate_active_root", counted_validate)
        monkeypatch.setattr(watch_transition_active, "_windows_private", counted_win_priv)

        assert owner.compute("register", _registration("fast-1", number=1))["registered"] is True
        assert owner.compute("register", _registration("fast-2", number=2))["registered"] is True
        assert owner.compute(
            "unregister", _registration("fast-1", number=1),
        )["unregistered"] is True

        assert iterdir_calls == 0
        assert validate_root_calls == 0
        assert dir_acl_calls == 0

        # Explicit invalidation blocks further reads/writes until fresh re-adoption.
        assert owner._active_authority is not None
        owner._active_authority.invalidate()
        with pytest.raises((StateWriteRefused, PermissionError)):
            owner.compute("register", _registration("blocked-after-invalidate", number=3))
        assert not owner.read_ready
        subs = json.loads(paths.isolated_subscriptions.read_bytes())["stateByVersion"]["1"]
        assert len(subs["subscriptions"]) == 1
    finally:
        owner.close(timeout=3)


def test_active_shutdown_restart_generation_validates_isolated_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    _commit_active_root(tmp_path, monkeypatch, legacy_doc=[])
    owner = _writer(tmp_path)
    try:
        owner.adopt_active_state_transition(timeout=3)
        owner.activate(timeout=3)
        # Lower generation requester is refused.
        low = owner.compute("shutdown", {"restart_engine_generation": WATCH_ENGINE_GENERATION - 1})
        assert "error" in low

        # Upgraded isolated state with higher engineGeneration refuses restart admission
        # and fences readiness, effects, and callback admission until fresh re-adoption.
        upgraded = json.loads(paths.isolated_subscriptions.read_bytes())
        upgraded["engineGeneration"] = WATCH_ENGINE_GENERATION + 1
        write_private(paths.isolated_subscriptions, upgraded, create_parent=False)
        refused = owner.compute("shutdown", {"restart_engine_generation": WATCH_ENGINE_GENERATION})
        assert "error" in refused
        assert not owner.read_ready
        assert not owner.daemon.effects_enabled
        assert owner.daemon._deliveries.legacy_fenced
        assert owner.compute(
            "register", _registration("fenced-after-restart"),
        )["retryable"] is True
        with pytest.raises(PermissionError):
            owner._check_callback_effects()

        # Restoring compatible isolated state still refuses on the invalidated authority;
        # a fresh active adoption succeeds and admits matching-generation shutdown.
        upgraded["engineGeneration"] = WATCH_ENGINE_GENERATION
        write_private(paths.isolated_subscriptions, upgraded, create_parent=False)
        still_invalid = owner.compute(
            "shutdown", {"restart_engine_generation": WATCH_ENGINE_GENERATION},
        )
        assert "error" in still_invalid
    finally:
        owner.close(timeout=3)

    fresh = _writer(tmp_path)
    try:
        fresh.adopt_active_state_transition(timeout=3)
        fresh.activate(timeout=3)
        ok = fresh.compute("shutdown", {"restart_engine_generation": WATCH_ENGINE_GENERATION})
        assert ok == {"shutting_down": True}
    finally:
        fresh.close(timeout=3)


def test_active_adoption_rechecks_authority_and_rejects_non_quiescent_or_unexpected_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _commit_active_root(tmp_path, monkeypatch, legacy_doc=[])
    seen: list[str] = []

    def deny(action: str) -> None:
        seen.append(action)
        raise PermissionError("controlled deny")

    denied = _writer(tmp_path, authorize=deny)
    try:
        with pytest.raises(PermissionError, match="controlled deny"):
            denied.adopt_active_state_transition(timeout=2)
        assert seen == ["adopt-active-state-transition"]
        assert not denied.writer_held
    finally:
        denied.close(timeout=2)

    owner = _writer(tmp_path)
    try:
        with pytest.raises(PermissionError, match="no installation transaction"):
            owner.adopt_active_state_transition(timeout=2, guard=object())  # type: ignore[arg-type]
        owner.adopt_active_state_transition(timeout=3)
        owner.activate(timeout=3)
        with pytest.raises(PermissionError, match="quiescence"):
            owner.adopt_active_state_transition(timeout=2)
        # Precondition refusal must leave existing active owner intact.
        assert owner.writer_held and owner.read_ready and owner.daemon.effects_enabled
    finally:
        owner.close(timeout=3)


def test_active_acquisitions_only_touch_writer_lock_never_historical_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = watch_state_paths(tmp_path)
    _commit_active_root(tmp_path, monkeypatch, legacy_doc=[_sample_subscription()])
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
        owner.adopt_active_state_transition(timeout=3)
        assert acquisitions == [paths.writer_lock]
    finally:
        owner.close(timeout=3)


def test_active_adoption_confirms_journal_durability_under_writer_lock_before_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests.watch_storage import StateCommitUncertain

    paths = watch_state_paths(tmp_path)
    _commit_active_root(tmp_path, monkeypatch, legacy_doc=[_sample_subscription("durable-1")])

    confirmed_under_lock: list[tuple[Path, bool]] = []
    real_confirm = watch_transition_active.confirm_private

    failing = _writer(tmp_path)
    try:
        def fail_confirm(target: Path) -> None:
            confirmed_under_lock.append((target, failing.writer_held))
            raise StateCommitUncertain("controlled active journal confirmation failure")

        with monkeypatch.context() as patched:
            patched.setattr(watch_transition_active, "confirm_private", fail_confirm)
            with pytest.raises(StateCommitUncertain, match="confirmation failure"):
                failing.adopt_active_state_transition(timeout=3)
        assert confirmed_under_lock == [(paths.journal, True)]
        assert failing.writer_held
        assert not failing.read_ready
        assert not failing.daemon.effects_enabled
        with pytest.raises(RuntimeError, match="read-ready"):
            failing.activate(timeout=1)
    finally:
        failing.close(timeout=3)

    # Once confirmation succeeds under writer.lock, adoption becomes read-ready.
    confirmed_under_lock.clear()
    ok_owner = _writer(tmp_path)
    try:
        def record_confirm(target: Path) -> None:
            confirmed_under_lock.append((target, ok_owner.writer_held))
            real_confirm(target)

        monkeypatch.setattr(watch_transition_active, "confirm_private", record_confirm)
        ok_owner.adopt_active_state_transition(timeout=3)
        assert confirmed_under_lock == [(paths.journal, True)]
        assert ok_owner.read_ready
    finally:
        ok_owner.close(timeout=3)


def test_governed_active_adoption_across_newer_installation_generations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Callable
    from typing import cast

    from test_watch_installation import _installation
    from test_watch_runtime import _advance_installation

    from agent_pull_requests import _installation_context as guest_env
    from agent_pull_requests.watch_installation import WatchInstallation

    monkeypatch.setattr(guest_env, "_is_wsl_guest", lambda: False)
    original = _installation(tmp_path)
    original.state_root.mkdir(parents=True)
    paths = watch_state_paths(original.state_root)
    paths.legacy_subscriptions.write_bytes(
        (json.dumps([_sample_subscription("gov-1")]) + "\n").encode("utf-8"),
    )
    paths.historical_lock.mkdir(mode=0o700)
    paths.retained_lock.write_bytes(b"original-lease")
    os.link(paths.retained_lock, paths.preparation_pin)
    orig_stat = paths.retained_lock.lstat()
    bar_stat = paths.historical_lock.lstat()
    orig_binding: Document = {
        "kind": "installation",
        "stateRoot": str(original.state_root),
        "installation": original.evidence(),
    }
    v1_sealed: Document = {
        "schema": "agent-pull-requests.watch-state-transition",
        "version": 1,
        "phase": "sealed-legacy",
        "binding": orig_binding,
        "lease": {"device": orig_stat.st_dev, "inode": orig_stat.st_ino},
        "seal": {
            "backend": "windows-move-no-replace",
            "barrier": {"device": bar_stat.st_dev, "inode": bar_stat.st_ino},
            "boot": None,
        },
    }
    write_private(paths.journal, v1_sealed, create_parent=False)
    _patch_windows_primitives(monkeypatch)

    advance = cast(Callable[[WatchInstallation, Path], WatchInstallation], _advance_installation)
    gen2 = advance(original, tmp_path)
    original.payload_root.rmdir()

    # Gen2 imports and commits active without gen1's payload present.
    importer = _writer(gen2.state_root)
    try:
        with gen2.transaction(timeout=3, environment={}) as guard:
            committed = importer.import_sealed_state_transition(
                timeout=10, installation=gen2, guard=guard,
            )
        assert committed["phase"] == "active"
    finally:
        importer.close(timeout=3)

    # Gen3 adopts active after gen2's payload is also removed.
    from test_watch_installation import api

    from agent_pull_requests.watch_installation import PLUGIN_ID

    gen3_payload = tmp_path / "payload-gen3"
    gen3_payload.mkdir()
    stamped3 = api.stamp_context(
        payload_root=gen3_payload, plugin_id=PLUGIN_ID,
        durable_home=gen2.durable_home,
        payload_version="3.0.0", payload_origin="explicit",
        source_descriptor={"source": "github", "repo": "example/one"},
        marketplace_key="one", expected_namespace_generation=gen2.namespace_generation,
        expected_install_generation=gen2.install_generation, environment={},
    )
    api.compare_and_swap_activation(
        context=gen2.receipt, durable_home=gen2.durable_home,
        expected_marketplace_id=gen2.marketplace_id,
        expected_plugin_id=PLUGIN_ID,
        expected_namespace_generation=stamped3["namespaceGeneration"],
        expected_install_generation=stamped3["generation"],
        expected_activation_generation=2,
        activation_mode="namespaced", activation_state="active",
        legacy_disposition="absent",
        legacy_probe={"declared": True, "result": "absent", "checkedAt": "2026-01-01T00:00:00Z"},
        environment={}, os_profile=gen2.os_profile,
    )
    gen3 = WatchInstallation.capture(
        receipt=gen2.receipt, plugin_root=gen2.plugin_root,
        payload_root=gen3_payload, durable_home=gen2.durable_home,
        os_profile=gen2.os_profile, environment={},
    )
    gen2.payload_root.rmdir()
    adopter = _writer(gen3.state_root)
    try:
        # Missing transaction guard must refuse before acquiring writer.lock.
        with pytest.raises(PermissionError, match="installation transaction"):
            adopter.adopt_active_state_transition(timeout=3, installation=gen3)
        assert not adopter.writer_held

        with gen3.transaction(timeout=3, environment={}) as guard:
            adopted = adopter.adopt_active_state_transition(
                timeout=10, installation=gen3, guard=guard,
            )
        assert adopted["origin"] == v1_sealed
        assert adopter.writer_held and adopter.read_ready and not adopter.daemon.effects_enabled

        # After the cutover transaction closes, live activation and isolated writes succeed.
        adopter.activate(timeout=3)
        assert adopter.compute("register", _registration("gov-2", number=99))["registered"] is True
        isolated = json.loads(paths.isolated_subscriptions.read_bytes())
        assert {e["subscriber_id"] for e in isolated["stateByVersion"]["1"]["subscriptions"]} == {
            "gov-1", "gov-2",
        }

        # After drain_and_release, governed resume cannot bypass adopt_active_state_transition.
        adopter.drain_and_release(timeout=3)
        with pytest.raises(PermissionError, match="adopt_active_state_transition"):
            adopter.resume(timeout=3)
        assert not adopter.writer_held
    finally:
        adopter.close(timeout=3)
