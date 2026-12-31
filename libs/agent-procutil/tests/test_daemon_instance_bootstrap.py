"""Paired native/bootstrap protocol controls without native execution."""

from __future__ import annotations

import copy
from collections.abc import Iterator
import contextlib
import errno
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from agent_procutil import _daemon_instance_bootstrap as bootstrap
from agent_procutil import _daemon_instance_io as record_io
from agent_procutil import _daemon_instance_records as records
from agent_procutil import _daemon_instance_shell as shell
from agent_procutil import _daemon_instance_store as store
from agent_procutil.daemon_instances import (
    INSTANCE_ENV, REGISTRY_ENV, DaemonInstanceReceipt, DaemonInstanceSpec,
)


@pytest.fixture
def native_record() -> dict[str, str]:
    return {
        "schema": "1", "bootstrap_protocol": "1", "bootstrap_phase": "native",
        "bootstrap_clock": bootstrap.CLOCK, "runtime_identity_kind": bootstrap.IDENTITY_KIND,
        "lifecycle": "finite-worker", "artifact_count": "0", "purpose": "unattended-test",
        "bootstrap_started_monotonic": "100", "bootstrap_deadline_monotonic": "120",
        "bootstrap_lease_deadline_monotonic": "110", "bootstrap_lease_hard_monotonic": "150",
        "ttl": "10", "created": "1000", "deadline": "1010", "hard_deadline": "1050",
    }


def test_native_clock_survives_prepared_handoff_and_wall_clock_rollback(
    native_record: dict[str, str],
) -> None:
    observation = bootstrap.BootstrapObservation(native_record)
    native_record["bootstrap_phase"] = "prepared"
    assert not observation.expired(native_record, wall=1, monotonic=109)
    assert observation.expired(native_record, wall=1, monotonic=110)
    bootstrap.renew(native_record, wall=1005, monotonic=105)
    assert native_record["bootstrap_lease_deadline_monotonic"] == "115.0"
    assert not observation.expired(native_record, wall=1, monotonic=114)
    assert observation.expired(native_record, wall=1, monotonic=115)
    assert observation.past_hard(120)
    assert native_record["bootstrap_deadline_monotonic"] == "120"


@pytest.mark.parametrize("field,value", [
    ("bootstrap_clock", "unknown"), ("bootstrap_deadline_monotonic", "nan"),
    ("bootstrap_deadline_monotonic", "100"), ("bootstrap_lease_hard_monotonic", "109"),
    ("runtime_identity_kind", "pid-only"),
    ("bootstrap_started_monotonic", None), ("bootstrap_deadline_monotonic", None),
    ("bootstrap_lease_deadline_monotonic", None), ("bootstrap_lease_hard_monotonic", None),
    ("ttl", None), ("deadline", None), ("hard_deadline", None),
])
def test_partial_or_malformed_native_receiver_refuses(
    native_record: dict[str, str], field: str, value: str | None,
) -> None:
    if value is None:
        native_record.pop(field)
    else:
        native_record[field] = value
    with pytest.raises(ValueError):
        bootstrap.bounds(native_record)


@pytest.mark.parametrize("field,value", [
    ("bootstrap_deadline_monotonic", "121"), ("hard_deadline", "1060"), ("ttl", "20"),
])
def test_native_renewal_never_revives_expiry_or_changes_original_hard_bound(
    native_record: dict[str, str], field: str, value: str,
) -> None:
    before = copy.deepcopy(native_record)
    with pytest.raises(ValueError, match="cannot be renewed"):
        bootstrap.renew(native_record, wall=1, monotonic=111)
    assert native_record == before
    observation = bootstrap.BootstrapObservation(native_record)
    native_record["bootstrap_phase"] = "prepared"
    native_record[field] = value
    with pytest.raises(ValueError, match="hard bound changed"):
        observation.expired(native_record, wall=1000, monotonic=105)


def test_finite_bootstrap_is_not_a_production_daemon_ttl(
    native_record: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    native_record.update(
        purpose="production", ttl="0", deadline="0", hard_deadline="0",
        bootstrap_lease_deadline_monotonic="0", bootstrap_lease_hard_monotonic="0",
    )
    monkeypatch.setattr(bootstrap, "monotonic", lambda: 121)
    assert store._expire(native_record, 1000)
    assert not store._expire({"purpose": "production"}, 1000)


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_record_descriptor_is_settled_when_stream_adoption_fails(
    monkeypatch: pytest.MonkeyPatch, cleanup_fails: bool,
) -> None:
    failure = OSError("stream adoption failed")
    cleanup = OSError("descriptor close failed")
    monkeypatch.setattr(os, "fdopen", Mock(side_effect=failure))
    close = Mock(side_effect=cleanup if cleanup_fails else None)
    monkeypatch.setattr(os, "close", close)
    with pytest.raises(OSError) as raised:
        record_io._fdopen(73, "r+b", buffering=0)
    assert raised.value is failure
    assert raised.value.__cause__ is (cleanup if cleanup_fails else None)
    close.assert_called_once_with(73)


@pytest.mark.parametrize("query_fails,cleanup_fails", [(True, False), (True, True), (False, True)])
def test_native_identity_preserves_query_error_and_reports_unconfirmed_handle_close(
    monkeypatch: pytest.MonkeyPatch, query_fails: bool, cleanup_fails: bool,
) -> None:
    import ctypes

    from agent_procutil import _daemon_instance_bootstrap_identity as bootstrap_identity

    path = Mock(spec=Path, drive="C:", anchor="C:\\")
    kernel = Mock()

    def filesystem(*args: object) -> bool:
        setattr(args[6], "value", "NTFS")
        return True

    kernel.GetVolumeInformationW.side_effect = filesystem
    kernel.CreateFileW.return_value = 41
    failure = OSError("native identity query failed")
    cleanup = OSError("native identity close failed")
    if query_fails:
        kernel.GetFileInformationByHandle.side_effect = failure
    kernel.CloseHandle.return_value = not cleanup_fails
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=kernel), raising=False)
    monkeypatch.setattr(ctypes, "WinError", Mock(return_value=cleanup), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 6, raising=False)
    with pytest.raises(OSError) as raised:
        bootstrap_identity.ntfs_identity(path)
    assert raised.value is (failure if query_fails else cleanup)
    assert raised.value.__cause__ is (cleanup if query_fails and cleanup_fails else None)
    kernel.CloseHandle.assert_called_once_with(41)


def test_native_production_control_is_not_renewed_by_a_test_owner(
    monkeypatch: pytest.MonkeyPatch, native_record: dict[str, str],
) -> None:
    native_record.update(
        purpose="production", ttl="0", deadline="0", hard_deadline="0", state="running",
        run_id="a" * 32, bootstrap_lease_deadline_monotonic="0", bootstrap_lease_hard_monotonic="0",
    )
    owner = {
        "registry_root": "synthetic-registry", "run_id": "a" * 32,
        "next_renew": 0.0, "ttl": "10",
    }
    owners = {"test": owner}
    monkeypatch.setattr(store, "_owners", owners)
    monkeypatch.setattr(store, "_guards", {})
    monkeypatch.setattr(store, "_monotonic_clock", lambda: 105)
    monkeypatch.setattr(store, "inspect", lambda *_args: [native_record])
    renewal = Mock(side_effect=AssertionError("production bootstrap renewal"))
    monkeypatch.setattr(store, "renew", renewal)
    monkeypatch.setattr(store, "_pause", Mock(wait=lambda *_args: owners.clear()))
    store._observe_expiry()
    renewal.assert_not_called()


def test_collection_cannot_reclassify_a_native_control_as_a_resident(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_record: dict[str, str],
) -> None:
    identity = records.ProcessIdentity(4200, "windows:123")
    receipt = records.reserve_for_process(
        DaemonInstanceSpec(
            "fixture", tmp_path / "runtime", Path(__file__).resolve(),
            registry_root=tmp_path / "registry",
        ), identity,
    )
    row = store._read(receipt.record_path)
    row.update(
        native_record, state="finished", pid=str(identity.pid), birth=identity.birth,
        purpose="production", lifecycle="resident", ttl="0", deadline="0", hard_deadline="0",
        bootstrap_lease_deadline_monotonic="0", bootstrap_lease_hard_monotonic="0",
    )
    store._write(receipt.record_path, row)
    original = receipt.record_path.read_bytes()
    monkeypatch.setattr(store, "identity_state", lambda *_args: "dead")
    assert store.cleanup(receipt, _collection=True).status == "held"
    assert receipt.record_path.read_bytes() == original


@pytest.mark.parametrize("wall,monotonic,expected", [
    (1008, 101, True), (1001, 108, True), (1001, 101, False),
], ids=["wall-first", "monotonic-first", "neither-due"])
def test_native_owner_renews_before_either_lease_clock_expires(
    monkeypatch: pytest.MonkeyPatch, native_record: dict[str, str],
    tmp_path: Path, wall: float, monotonic: float, expected: bool,
) -> None:
    native_record.update(state="running", run_id="a" * 32, instance_id="b" * 32)
    registry = tmp_path / "registry"
    owner = {
        "registry_root": str(registry), "run_id": "a" * 32,
        "next_renew": 0.0, "ttl": "10",
    }
    owners = {"test": owner}
    monkeypatch.setattr(store, "_owners", owners)
    monkeypatch.setattr(store, "_guards", {})
    monkeypatch.setattr(store, "_monotonic_clock", lambda: monotonic)
    monkeypatch.setattr(bootstrap, "monotonic", lambda: monotonic)
    monkeypatch.setattr(store, "_wall_clock", lambda: wall)
    monkeypatch.setattr(store, "inspect", lambda *_args: [native_record])
    renewal = Mock()
    monkeypatch.setattr(store, "renew", renewal)
    monkeypatch.setattr(store, "_pause", Mock(wait=lambda *_args: owners.clear()))
    store._observe_expiry()
    if expected:
        renewal.assert_called_once_with(DaemonInstanceReceipt("b" * 32, registry))
    else:
        renewal.assert_not_called()


@pytest.mark.parametrize("requested", ["recorded", "different"])
def test_handoff_validation_never_creates_a_runtime_anchor(
    tmp_path: Path, native_record: dict[str, str], requested: str,
) -> None:
    recorded = tmp_path / "recorded"
    runtime = tmp_path / requested
    native_record.update(
        state="running", service="fixture", runtime_root=str(recorded),
        source=str(Path(__file__).resolve()), source_member="",
    )
    with pytest.raises(FileNotFoundError):
        bootstrap.validate_handoff(native_record, {
            "service": "fixture", "runtime_root": str(runtime), "source": native_record["source"],
        })
    assert not recorded.exists() and not runtime.exists()


@pytest.mark.parametrize("contention,expired_clock", [
    ("none", "hard"), ("guard", "monotonic"), ("guard", "wall"),
    ("record", "monotonic"), ("record", "wall"),
])
def test_paired_shell_handoff_keeps_instance_and_contains_before_prepared_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_record: dict[str, str],
    contention: str, expired_clock: str,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_DAEMON_TEST_CONTEXT", raising=False)
    owner = Mock(identity=records.ProcessIdentity(4200, "windows:123"), scopes=None)
    owner.contain.return_value = r"Local\ce-owned-job-" + "a" * 32
    parameters = {
        "service": "fixture", "runtime_root": str(tmp_path / "runtime"),
        "source": str(Path(__file__).resolve()), "registry_root": str(tmp_path / "registry"),
        "purpose": "production",
    }
    receipt = records.reserve_for_process(
        DaemonInstanceSpec(
            "fixture", Path(parameters["runtime_root"]), Path(parameters["source"]),
            registry_root=Path(parameters["registry_root"]),
        ), owner.identity,
    )
    record = store._read(receipt.record_path)
    original = receipt.record_path.read_bytes()
    with pytest.raises(ValueError, match="ordinary records cannot use native-bootstrap-enter"):
        records.admit_for_process(receipt, owner.identity, native_bootstrap=True)
    assert receipt.record_path.read_bytes() == original
    record.update(native_record, state="running", pid=str(owner.identity.pid), birth=owner.identity.birth)
    store._write(receipt.record_path, record)
    monkeypatch.setattr(bootstrap, "monotonic", lambda: 105)
    monkeypatch.setattr(bootstrap, "runtime_identity_matches", lambda *_args: True)
    monkeypatch.setattr(store, "_wall_clock", lambda: 1005)
    session = shell.ShellInstanceSession(owner)
    environment = {INSTANCE_ENV: receipt.instance_id, REGISTRY_ENV: str(receipt.registry_root)}
    before = receipt.record_path.read_bytes()
    with pytest.raises(ValueError, match="paired prepared receiver"):
        session.dispatch({"command": "enter", "parameters": parameters, "environment": environment})
    assert receipt.record_path.read_bytes() == before
    owner.contain.assert_not_called()

    def contain(_environment: dict[str, str]) -> str:
        assert store._read(receipt.record_path)["bootstrap_phase"] == "native"
        return "fixture-scopes"

    owner.contain.side_effect = contain
    result = session.dispatch({
        "command": "native-bootstrap-enter", "parameters": parameters, "environment": environment,
    })
    assert isinstance(result, dict)
    assert result["instance_id"] == receipt.instance_id and result["job_scopes"] == "fixture-scopes"
    prepared = store._read(receipt.record_path)
    assert prepared["pid"] == record["pid"] and prepared["birth"] == record["birth"]
    assert prepared["bootstrap_phase"] == "prepared"
    assert prepared["bootstrap_deadline_monotonic"] == "120"
    artifact = Path(parameters["runtime_root"]) / "retained.log"
    artifact.write_text("application work", encoding="utf-8")
    before_artifact = receipt.record_path.read_bytes()
    with pytest.raises(ValueError, match="do not own application artifacts"):
        store.add_artifact(receipt, artifact)
    assert receipt.record_path.read_bytes() == before_artifact
    assert artifact.read_text(encoding="utf-8") == "application work"
    session.observe()
    owner.retire.assert_not_called()
    prepared = store._read(receipt.record_path)
    prepared.update(bootstrap_lease_deadline_monotonic="115", deadline="1015")
    store._write(receipt.record_path, prepared)
    monkeypatch.setattr(bootstrap, "monotonic", lambda: 111)
    monkeypatch.setattr(store, "_wall_clock", lambda: 1011)
    session.observe()
    owner.retire.assert_not_called()
    if contention == "guard":
        monkeypatch.setattr(session, "_guard_lock", Mock(acquire=Mock(return_value=False)))
    elif contention == "record":
        @contextlib.contextmanager
        def busy(*_args: object, **_kwargs: object) -> Iterator[Path]:
            raise BlockingIOError(errno.EAGAIN, "instance record busy")
            yield

        monkeypatch.setattr(store, "_locked", busy)
    monkeypatch.setattr(bootstrap, "monotonic", lambda: 114)
    monkeypatch.setattr(store, "_wall_clock", lambda: 1014)
    session.observe()
    owner.retire.assert_not_called()
    monkeypatch.setattr(bootstrap, "monotonic", lambda: {
        "hard": 121, "monotonic": 115, "wall": 114,
    }[expired_clock])
    monkeypatch.setattr(store, "_wall_clock", lambda: 1015 if expired_clock == "wall" else 1014)
    session.observe()
    owner.retire.assert_called_once_with()
