"""Focused O(1) lookup tests for agent_procutil.daemon_instances.inspect_instance."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_procutil import _daemon_instance_store as store
from agent_procutil.daemon_instances import (
    DaemonInstanceSpec,
    inspect_instance,
    reserve_instance,
)


def test_inspect_instance_reads_single_record_in_o1_without_scanning_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "registry"
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    receipt = reserve_instance(DaemonInstanceSpec(
        "agent-dispatch", runtime, Path(__file__), purpose="production", registry_root=root,
    ))
    other = reserve_instance(DaemonInstanceSpec(
        "agent-dispatch", runtime, Path(__file__), purpose="production", registry_root=root,
    ))

    def fail_scan(_root: Path) -> list[Path]:
        raise AssertionError("inspect_instance must not scan the whole registry")

    monkeypatch.setattr(store, "_inventory_paths", fail_scan)
    row = inspect_instance(receipt.instance_id, root)
    assert row is not None
    assert row["instance_id"] == receipt.instance_id
    assert row["service"] == "agent-dispatch"

    # Missing, invalid, and corrupt records fail safely.
    assert inspect_instance("0" * 32, root) is None
    assert inspect_instance("../escape", root) is None
    assert inspect_instance("not-hex", root) is None
    (root / f"{other.instance_id}.instance").write_text("not-valid-record", encoding="utf-8")
    corrupt = inspect_instance(other.instance_id, root)
    assert corrupt == {
        "instance_id": other.instance_id, "state": "held", "reason": "invalid-record",
    }

    # Missing registry root returns None without creating it.
    absent = tmp_path / "absent-registry"
    assert inspect_instance(receipt.instance_id, absent) is None
    assert not absent.exists()
