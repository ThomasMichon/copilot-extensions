"""Scheduled inventory needs the same explicit project as its eventual update."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from agent_worktrees import config, invocation_project, project_routing

ProjectResolver = Callable[[str | None], tuple[str | None, Path | None]]
ProjectRouter = Callable[
    [list[str], str | None, ProjectResolver, Callable[[Path], bool], Callable[[list[str]], bool]],
    bool,
]


@pytest.mark.parametrize("explicit", [False, True])
def test_inventory_routing_from_neutral_scheduler_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    neutral, anchor = tmp_path / "scheduled-task", tmp_path / "repository"
    neutral.mkdir()
    anchor.mkdir()
    monkeypatch.chdir(neutral)
    monkeypatch.setattr(config, "_ACTIVE_PROJECT", None)
    command = [*(["-p", "example"] if explicit else []), "update", "--inventory", "--json"]
    extract = cast(
        Callable[[list[str]], tuple[list[str], str | None]],
        invocation_project._extract_project_flag,
    )
    remaining, project = extract(command)
    resolved: list[str | None] = []

    def resolve(value: str | None) -> tuple[str | None, Path | None]:
        resolved.append(value)
        return (value, anchor) if value else (None, None)

    route = cast(ProjectRouter, invocation_project.resolve_invocation_project)
    assert route(
        remaining, project, resolve, lambda selected: False,
        project_routing._is_no_project_invocation,
    ) is explicit
    assert resolved == ["example" if explicit else None]
    assert config.active_project() == ("example" if explicit else None)
    assert Path.cwd() == (anchor if explicit else neutral)
