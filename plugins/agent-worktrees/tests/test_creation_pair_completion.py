"""Pair summaries cannot turn failed receiving composition into completion."""

from __future__ import annotations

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
