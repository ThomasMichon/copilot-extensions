"""footprint migrate publishes the follow record and fences writers around its copy window."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from _footprint_migration_fixtures import (
    FakeSteps,
    isolate_home,
    journal,
    legacy_profile,
    run,
    selector,
)

from worktree_manager import footprint_follow as follow
from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_processes as processes


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return isolate_home(tmp_path, monkeypatch)


def _record(home: Path) -> tuple[str | None, dict[str, object] | None]:
    path = follow.folder(home) / "follow"
    word = path.read_text("ascii").strip() if path.exists() else None
    return word, follow.read_selected(home)


def test_apply_fences_the_copy_window_then_publishes_the_record(home: Path) -> None:
    legacy_profile(home)
    fenced: list[bool] = []
    seen: dict[str, object] = {}

    def enumerate_processes() -> list[processes.ProcessInfo]:
        fenced.append(follow.fence_active(home))
        if fenced[-1]:
            # The migration's own lifecycle verbs pass its fence.
            seen.setdefault("owner", os.environ.get(follow.FENCE_OWNER_ENV))
        return []

    def during_switch() -> None:
        # Services start after the selector and record are published, unfenced.
        seen["switch"] = follow.fence_active(home)
        seen["record"] = _record(home)[0]

    steps = FakeSteps(home, on_switch=during_switch)
    result = run(migration.apply, home, steps, enumerator=enumerate_processes)

    assert result["outcome"] == "applied", result
    # The plan's census runs unfenced; the drain after quiesce runs fenced.
    assert fenced[0] is False and fenced[-1] is True, fenced
    assert seen == {"owner": result["migrationId"], "switch": False, "record": "new"}
    assert follow.FENCE_OWNER_ENV not in os.environ
    assert not (follow.folder(home) / "fence").exists()
    word, record = _record(home)
    assert word == "new" and selector(home) == "new\n"
    assert record is not None and record["migrationId"] == result["migrationId"]
    legacy = home / ".agent-dispatch"
    new = home / ".copilot-extensions" / "apps" / "agent-dispatch"
    assert follow.follow_root(legacy / "tasks.sqlite3", home) == new / "tasks.sqlite3"
    assert follow.follow_root(legacy / "versions" / "0.1.0", home) == legacy / "versions" / "0.1.0"
    assert journal(result)["follow"] == "new"


def test_rollback_republishes_the_record_for_the_legacy_side(home: Path) -> None:
    legacy_profile(home)
    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied

    result = run(migration.rollback, home, FakeSteps(home))

    assert result["outcome"] == "rolled-back", result
    word, record = _record(home)
    assert word == "legacy" and selector(home) == "legacy\n"
    assert record is not None and record["direction"] == "new-to-legacy"
    new = home / ".copilot-extensions" / "apps" / "agent-dispatch" / "tasks.sqlite3"
    assert follow.follow_root(new, home) == home / ".agent-dispatch" / "tasks.sqlite3"
    assert not (follow.folder(home) / "fence").exists()


def test_a_reverted_switch_puts_back_the_record_readers_saw(home: Path) -> None:
    legacy_profile(home)
    steps = FakeSteps(home, problems=({"reason": "launcher-missing"},))

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert selector(home) == "legacy\n"
    assert _record(home) == (None, None)
    assert "follow" not in journal(result)
    assert not (follow.folder(home) / "fence").exists()
    # Nothing maps while no record names the selected side.
    dispatch = home / ".agent-dispatch" / "tasks.sqlite3"
    assert follow.follow_root(dispatch, home) == dispatch


def test_a_reverted_rollback_restores_the_forward_record(home: Path) -> None:
    legacy_profile(home)
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    before = follow.capture(home)

    result = run(migration.rollback, home, FakeSteps(home, problems=({"reason": "x"},)))

    assert result["outcome"] == "failed", result
    assert selector(home) == "new\n"
    assert follow.capture(home) == before


def test_a_kept_switch_keeps_the_published_record(home: Path) -> None:
    legacy_profile(home)
    steps = FakeSteps(
        home, problems=({"reason": "launcher-missing"},),
        unswitch_error=RuntimeError("service would not stop"),
    )

    result = run(migration.apply, home, steps)

    assert result["resumeSkipped"] == "switch-committed", result
    assert selector(home) == "new\n"
    assert _record(home)[0] == "new"
    assert journal(result)["follow"] == "new"


def test_a_stop_before_copy_lowers_the_fence_and_publishes_nothing(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    holder = processes.ProcessInfo(
        pid=4242, parent=1,
        exe=str(home / ".agent-dispatch" / "versions" / "0.1.0" / "python.exe"),
        cmdline="python.exe -m agent_dispatch",
    )

    result = run(migration.apply, home, FakeSteps(home), enumerator=lambda: [holder])

    assert result["outcome"] == "stopped-before-copy", json.dumps(result)
    assert not (follow.folder(home) / "fence").exists()
    assert _record(home) == (None, None)
    assert not (home / ".copilot-extensions" / "install-footprint").exists()