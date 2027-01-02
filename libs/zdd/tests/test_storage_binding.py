"""Verify that storage evidence survives only a known route transition."""

from pathlib import Path

from zdd import routing, storage_binding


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
