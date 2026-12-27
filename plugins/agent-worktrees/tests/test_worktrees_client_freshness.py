"""The point-read client honors expiry even when the wire omits a stale label."""

from __future__ import annotations

import json
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import config, list_cache, worktrees_client
from agent_worktrees.worktrees_runtime import WorktreesRuntime

_PROJECT = "freshness-example"
_REQUEST = {"contract_version": 1, "project": _PROJECT}
_OVERDUE = {"refreshed_age_s": 103.0, "bound_s": 90.0}


@pytest.fixture
def resident(tmp_path: Path) -> tuple[WorktreesRuntime, list[float]]:
    clock = [0.0]
    owner = WorktreesRuntime(
        tmp_path / "worktrees-current.sqlite3", now=lambda: clock[0], freshness_bound=90.0,
    )
    owner.activate()
    owner.publish(_PROJECT, [{"id": "old"}], observed_at=0)
    clock[0] = 103.0
    return owner, clock


@pytest.mark.parametrize("explicit_null", [False, True])
def test_passive_list_marks_an_unlabeled_overdue_roster(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    resident: tuple[WorktreesRuntime, list[float]],
    explicit_null: bool,
) -> None:
    owner, _ = resident
    reads: list[bool] = []

    def read(payload: dict[str, Any]) -> dict[str, Any]:
        reads.append(payload.get("passive") is True)
        result = owner.handle(payload)
        assert result["projection"]["freshness"] == _OVERDUE
        result.pop("availability")
        if explicit_null:
            result["availability"] = None
        return result

    monkeypatch.setattr(config, "project_name", lambda: _PROJECT)
    monkeypatch.setattr(list_cache, "note_demand", lambda *a, **k: pytest.fail("passive demand"))
    monkeypatch.setattr(worktrees_client, "_control_client", lambda: SimpleNamespace(
        worktrees_read=read,
    ))
    try:
        assert worktrees_client.emit_current(Namespace(
            passive=True, tracking_status="all", all=True, include_other_platforms=True,
        )) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["availability"]["status"] == "stale"
        assert [row["id"] for row in result["worktrees"]] == ["old"]
        assert reads == [True]
        assert owner.demand_projects() == set()
    finally:
        owner.shutdown()


def test_waiting_read_skips_unlabeled_overdue_rows_until_owner_refreshes(
    monkeypatch: pytest.MonkeyPatch, resident: tuple[WorktreesRuntime, list[float]],
) -> None:
    owner, clock = resident
    reads = []

    def read(payload: dict[str, Any]) -> dict[str, Any]:
        reads.append(payload)
        if len(reads) == 2:
            owner.publish(_PROJECT, [{"id": "fresh"}], observed_at=clock[0])
        result = owner.handle(payload)
        assert "availability" not in result
        if len(reads) == 1:
            assert result["projection"]["freshness"] == _OVERDUE
        return result

    monkeypatch.setattr(worktrees_client, "_control_client", lambda: SimpleNamespace(
        worktrees_read=read,
    ))
    try:
        result = worktrees_client.read_current(_REQUEST, recover=False, wait=True)
        assert [row["id"] for row in result["worktrees"]] == ["fresh"]
        assert len(reads) == 2
    finally:
        owner.shutdown()
