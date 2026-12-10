"""Verify plugin_preparation honors COPILOT_HOME when home is not explicitly pinned."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_worktrees import plugin_preparation as preparation


def test_observe_without_explicit_home_honors_copilot_home_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_home = tmp_path / "user"
    user_home.mkdir()
    dev_drive_copilot = tmp_path / "dev-drive" / "copilot"
    dev_drive_copilot.mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(Path, "home", lambda: user_home)
    monkeypatch.setenv("COPILOT_HOME", str(dev_drive_copilot))

    observed = preparation.observe(repo)

    assert observed["payloadsReady"] is True
    assert observed["entries"] == []


def test_observe_with_explicit_home_still_rejects_mismatched_copilot_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_home = tmp_path / "user"
    (user_home / ".copilot").mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "other"))

    with pytest.raises(preparation.PreparationError, match="inventory owner"):
        preparation.observe(repo, home=user_home)
