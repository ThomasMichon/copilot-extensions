"""Verify that storage evidence survives only a known route transition."""

from pathlib import Path

import pytest
from zdd import diagnostics, routing, storage_binding


def test_storage_binding_follows_the_selected_state_and_exact_rollback(tmp_path: Path) -> None:
    old, _ = routing.publish_active_with_previous_guarded(
        tmp_path, bind="127.0.0.1", port=9281, pid=101, attest_storage=lambda _: "a" * 64,
    )
    new, _ = routing.publish_active_with_previous_guarded(
        tmp_path, bind="127.0.0.1", port=9282, pid=202, expected_active=old,
        demote_existing=True, attest_storage=lambda _: "b" * 64,
    )
    table = routing.read_table(tmp_path, strict=True)
    assert table is not None
    assert storage_binding.storage_boundary(table, new.to_dict()) == "b" * 64
    assert storage_binding.storage_boundary(table, old.to_dict()) == "a" * 64

    assert routing.restore_previous_if_owner(tmp_path, pid=202, generation=new.generation)
    restored = routing.read_table(tmp_path, strict=True)
    assert restored is not None and restored["active"]["generation"] > new.generation
    assert storage_binding.storage_boundary(restored, restored["active"]) == "a" * 64

    unknown = routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=101, demote_existing=True)
    unknown_table = routing.read_table(tmp_path, strict=True)
    assert unknown_table is not None and storage_binding.storage_boundary(unknown_table, unknown.to_dict()) is None


@pytest.mark.parametrize("transition", ["watchdog", "guarded-rollback"])
def test_native_republication_preserves_the_verified_original_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transition: str,
) -> None:
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    old, _ = routing.publish_active_with_previous_guarded(
        tmp_path, bind="127.0.0.1", port=9281, pid=101, attest_storage=lambda _: "a" * 64,
    )
    new, _ = routing.publish_active_with_previous_guarded(
        tmp_path, bind="127.0.0.1", port=9282, pid=202, expected_active=old,
        demote_existing=True, attest_storage=lambda _: "b" * 64,
    )
    if transition == "watchdog":
        outcome = routing.reap_stale_active(
            tmp_path, listening=lambda _, port: port == old.port, pid_alive=lambda pid: pid == old.pid,
        )
        assert outcome["promoted_port"] == old.port
    else:
        routing.publish_active_with_previous_guarded(
            tmp_path, bind=old.bind, port=old.port, pid=old.pid, version=old.version,
            process_start_time=old.process_start_time, expected_active=new, demote_existing=True,
        )
    table = routing.read_table(tmp_path, strict=True)
    assert table is not None and table["active"]["generation"] > new.generation
    assert storage_binding.storage_boundary(table, table["active"]) == "a" * 64


@pytest.mark.parametrize("transition", ["watchdog", "clean-shutdown"])
def test_retired_storage_proof_is_not_a_fallback_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transition: str,
) -> None:
    old, _ = routing.publish_active_with_previous_guarded(
        tmp_path, bind="127.0.0.1", port=9281, pid=101, attest_storage=lambda _: "a" * 64,
    )
    if transition == "watchdog":
        assert routing.reap_stale_active(tmp_path, listening=lambda *_: False, pid_alive=lambda _: False)["reaped"]
    else:
        assert routing.clear_if_owner(tmp_path, pid=101)
    table = routing.read_table(tmp_path, strict=True)
    assert table is not None and "active" not in table and "previous" not in table
    assert storage_binding.predecessor_evidence(table) == old.to_dict()
    assert storage_binding.storage_boundary(table, old.to_dict()) == "a" * 64
    monkeypatch.setattr(routing, "_listening", lambda *_args, **_kwargs: True)
    assert routing.read_active_endpoint(tmp_path) is None
    successor = routing.publish_active(tmp_path, bind="127.0.0.1", port=9282, pid=202)
    assert successor.generation > old.generation


def test_guarded_rollback_after_clear_rebinds_exact_predecessor_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    old, _ = routing.publish_active_with_previous_guarded(
        tmp_path, bind="127.0.0.1", port=9281, pid=101, attest_storage=lambda _: "a" * 64,
    )
    new, _ = routing.publish_active_with_previous_guarded(
        tmp_path, bind="127.0.0.1", port=9282, pid=202, expected_active=old,
        demote_existing=True, attest_storage=lambda _: "b" * 64,
    )
    assert routing.clear_if_owner(tmp_path, pid=202)
    evidence = routing.read_table(tmp_path, strict=True)
    assert evidence is not None
    assert storage_binding.predecessor_evidence(evidence) == new.to_dict()
    assert routing.read_active_endpoint(tmp_path, verify_listener=False) is None

    restored, _ = routing.publish_active_with_previous_guarded(
        tmp_path, bind=old.bind, port=old.port, pid=old.pid, version=old.version,
        process_start_time=old.process_start_time, expected_active=None,
    )
    table = routing.read_table(tmp_path, strict=True)
    assert table is not None and restored.generation > new.generation
    assert storage_binding.storage_boundary(table, restored.to_dict()) == "a" * 64


def test_rollback_of_first_publication_keeps_nonroutable_storage_proof(tmp_path: Path) -> None:
    old, _ = routing.publish_active_with_previous_guarded(
        tmp_path, bind="127.0.0.1", port=9281, pid=101, attest_storage=lambda _: "a" * 64,
    )
    assert routing.clear_if_owner(tmp_path, pid=101)
    failed, previous = routing.publish_active_with_previous_guarded(
        tmp_path, bind="127.0.0.1", port=9282, pid=202, expected_active=None,
        demote_existing=True, attest_storage=lambda _: "a" * 64,
    )
    assert previous is None
    assert routing.restore_previous_if_owner(tmp_path, pid=202, generation=failed.generation)
    table = routing.read_table(tmp_path, strict=True)
    assert table is not None and "active" not in table and "previous" not in table
    assert routing.read_active_endpoint(tmp_path, verify_listener=False) is None
    assert storage_binding.predecessor_evidence(table) == failed.to_dict()
    assert storage_binding.storage_boundary(table, failed.to_dict()) == "a" * 64
    assert not routing.restore_previous_if_owner(tmp_path, pid=101, generation=old.generation)
