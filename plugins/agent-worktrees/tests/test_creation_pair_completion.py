"""Pair summaries cannot turn failed receiving composition into completion."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from agent_worktrees.creation_pair_completion import complete_created_pair
from agent_worktrees import receiving_creation_recovery

if TYPE_CHECKING:
    from agent_worktrees.config import Config
    from agent_worktrees.tracking import WorktreeRecord

# These paths never read the configuration; the receiving-journal check is stubbed.
_NO_CONFIG = cast("Config", None)


@pytest.mark.parametrize("action", ["no-op", "retired", "error"])
def test_pair_error_never_completes_receiving_creation(
    monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    record = cast("WorktreeRecord", SimpleNamespace(
        kind="session", worktree_id="original", platform="linux", machine_identity=None,
        worktree_path="/synthetic/child", receiving_allocation_present=True,
    ))
    monkeypatch.setattr(receiving_creation_recovery, "requires_pair", lambda *a: False)
    with pytest.raises(RuntimeError, match="pairing remains incomplete"):
        complete_created_pair(
            _NO_CONFIG, record, timestamp="20261026-123456", suffix="abcd", no_pair=False,
            carve=lambda *a, **k: {"pair_id": "original"},
            stamp=lambda *a, **k: {"action": action, "pair_error": "invalid live pair"},
        )


@pytest.mark.parametrize("no_pair", [False, True])
def test_original_required_pair_cannot_complete_from_none_callbacks(
    monkeypatch: pytest.MonkeyPatch, no_pair: bool,
) -> None:
    record = cast("WorktreeRecord", SimpleNamespace(
        kind="session", worktree_id="original", platform="linux", machine_identity=None,
        worktree_path="/synthetic/child", receiving_allocation_present=True,
    ))
    monkeypatch.setattr(receiving_creation_recovery, "requires_pair", lambda *a: True)
    with pytest.raises(RuntimeError, match="pairing remains incomplete"):
        complete_created_pair(
            _NO_CONFIG, record, timestamp="20261026-123456", suffix="abcd", no_pair=no_pair,
            carve=lambda *a, **k: None, stamp=lambda *a, **k: None,
        )


def test_intentional_nonreceiving_no_pair_does_not_consult_receiving_journal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = cast("WorktreeRecord", SimpleNamespace(kind="session", receiving_allocation_present=False))
    monkeypatch.setattr(
        receiving_creation_recovery, "requires_pair",
        lambda *a: pytest.fail("ordinary creation must not inspect a receiving journal"),
    )
    assert complete_created_pair(
        _NO_CONFIG, record, timestamp="20261026-123456", suffix="abcd", no_pair=True,
        carve=lambda *a, **k: pytest.fail("intentional no-pair must not carve"),
        stamp=lambda *a, **k: pytest.fail("intentional no-pair must not stamp"),
    )


def test_bridge_kind_carves_and_stamps_paired_knowledge_while_system_skips() -> None:
    calls: list[str] = []

    def carve(*_args: object, **_kwargs: object) -> dict[str, object]:
        calls.append("carve")
        return {"pair_id": "bridge-wt"}

    def stamp(*_args: object, **_kwargs: object) -> dict[str, object]:
        calls.append("stamp")
        return {"action": "composed"}

    bridge_record = cast("WorktreeRecord", SimpleNamespace(
        kind="bridge", worktree_id="bridge-wt", platform="linux", machine_identity=None,
        worktree_path="/synthetic/bridge", receiving_allocation_present=False,
    ))
    assert complete_created_pair(
        _NO_CONFIG, bridge_record, timestamp="20261026-123456", suffix="abcd", no_pair=False,
        carve=carve,
        stamp=stamp,
    )
    assert calls == ["carve", "stamp"]

    system_record = cast("WorktreeRecord", SimpleNamespace(
        kind="system", worktree_id="sys-wt", platform="linux", machine_identity=None,
        worktree_path="/synthetic/sys", receiving_allocation_present=False,
    ))
    assert complete_created_pair(
        _NO_CONFIG, system_record, timestamp="20261026-123456", suffix="abcd", no_pair=False,
        carve=lambda *a, **k: pytest.fail("system worktree must not carve a knowledge pair"),
        stamp=lambda *a, **k: pytest.fail("system worktree must not stamp a knowledge pair"),
    )


def test_legacy_pending_bridge_receiving_allocation_recovers_original_child_after_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import config as cfg, creation_requests, execution_spaces, owned_worktree as allocation, tracking, worktree_creation
    from agent_worktrees import receiving_allocation as receiving
    from agent_worktrees.worktree_allocation_receiver import receive
    from test_worktree_creation_seed import _create_config, _stub_create_worktree_core_internals

    config = _create_config(tmp_path)
    records = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: records)
    monkeypatch.setattr(cfg, "load_project_config", lambda *a, **k: config)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)
    context = execution_spaces.current_execution_context(config)
    admission = receiving.ReceivingAllocation.from_fields({
        "origin": "remote/parent/origin", "request_id": "legacy-bridge", "token": "b" * 32,
        "target": {
            "machine": context.execution_machine, "project": config.repo_name,
            "options": {"kind": "bridge", "no_pair": False},
        },
    })
    payload: dict[str, object] = {
        "schema": allocation.SCHEMA,
        "version": allocation.VERSION,
        **admission.to_fields(),
        "identity": None,
    }
    original_create = tracking.create_new_record

    def interrupt_after_first_save(*args: object, **kwargs: object) -> tracking.WorktreeRecord:
        original_create(*args, **kwargs)  # type: ignore[arg-type]
        raise RuntimeError("simulated interruption before receiving completion")

    monkeypatch.setattr(tracking, "create_new_record", interrupt_after_first_save)
    with pytest.raises(RuntimeError, match="simulated interruption"):
        receive("create", payload, config)
    monkeypatch.setattr(tracking, "create_new_record", original_create)

    # Simulate a pre-upgrade pending journal where bridge allocations wrote pairing=None.
    row = creation_requests.inspect(config, admission.key)
    assert row is not None and row["status"] == "pending"
    saved_wt = dict(row["worktree"])
    saved_recovery = dict(saved_wt["receiving_recovery"])
    saved_recovery["pairing"] = None
    saved_wt["receiving_recovery"] = saved_recovery
    receiving_creation_recovery._update_pending(config, admission, row, saved_wt, complete=False)

    child = tracking.load_record(next(records.glob("*.yaml")))
    assert child.kind == "bridge"
    assert receiving_creation_recovery.requires_pair(child, config) is False

    monkeypatch.setattr(
        worktree_creation._core(), "_carve_paired_knowledge",
        lambda *a, **k: pytest.fail("legacy unpaired bridge recovery must not carve a new pair"),
    )
    recovered = receive("inspect", payload, config)
    assert recovered["status"] == "allocated"
    assert recovered["identity"] == receiving.record_identity(child).to_dict()
