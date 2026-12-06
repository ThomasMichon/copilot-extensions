"""Filtered packets retain every file, bounded groups and empty-selection errors."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any, cast

import pytest

SCRIPT = Path(__file__).with_name("run-plugin-tests.py")
_prior_path = sys.path.copy()
sys.path.insert(0, str(SCRIPT.parent))
try:
    _spec = importlib.util.spec_from_file_location("filtered_subsuite_runner", SCRIPT)
    assert _spec and _spec.loader
    runner: Any = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = runner
    _spec.loader.exec_module(runner)
finally:
    sys.path[:] = _prior_path


@pytest.fixture
def packet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, list[list[str]], list[int]]:
    root = tmp_path / "alpha"
    tests = root / "tests"
    tests.mkdir(parents=True)
    for number in range(5):
        (tests / f"test_{number}.py").write_text("def test_selected(): pass\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_SCRATCH_ROOT", str(tmp_path / "scratch"))
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setattr(runner, "_has_suite", lambda name: True)
    monkeypatch.setattr(runner, "_plugin_dir", lambda name: root)
    monkeypatch.setattr(runner, "_ensure_venv", lambda *args, **kwargs: Path("fake-python"))
    monkeypatch.setattr(runner, "sys", SimpleNamespace(**{**vars(sys), "platform": "win32"}))
    calls: list[list[str]] = []
    outcomes: list[int] = []

    def execute(command: list[str], **kwargs: Any) -> int:
        calls.append(command)
        assert kwargs["limits"].wall_seconds <= 17
        assert kwargs["limits"].max_processes == 11
        return outcomes.pop(0) if outcomes else 0

    monkeypatch.setattr(runner, "run_contained", execute)
    return root, calls, outcomes


def invoke(*, keyword: str | None = None, guards: bool = False, selection: Path | None = None) -> int:
    return cast(int, runner.run_plugin(
        "alpha", "uv", reinstall=False, kexpr=keyword, guards=guards,
        selection_file=selection,
        limits=runner.Limits(wall_seconds=17, max_processes=11),
        plugin_timeout=60, test_timeout=30, max_files_per_subsuite=2,
    ))


def files(command: list[str]) -> list[str]:
    return [argument for argument in command if argument.endswith(".py")]


@pytest.mark.parametrize("mode", ["keyword", "guard"])
def test_filtered_batches_preserve_files_and_continue_after_empty_groups(
    packet: tuple[Path, list[list[str]], list[int]], mode: str,
) -> None:
    root, calls, outcomes = packet
    outcomes.extend([5, 0, 5])
    assert invoke(keyword="selected" if mode == "keyword" else None, guards=mode == "guard") == 0
    assert [len(files(command)) for command in calls] == [2, 2, 1]
    assert [path for command in calls for path in files(command)] == [
        str(path.relative_to(root)) for path in sorted((root / "tests").glob("test_*.py"))
    ]
    expected_filter = ["-k", "selected"] if mode == "keyword" else ["-m", "guard"]
    for command in calls:
        assert expected_filter in [command[index:index + 2] for index in range(len(command))]


def test_keyword_packet_with_no_selected_tests_still_fails(
    packet: tuple[Path, list[list[str]], list[int]],
) -> None:
    _root, calls, outcomes = packet
    outcomes.extend([5, 5, 5])
    assert invoke(keyword="absent") == 5
    assert [len(files(command)) for command in calls] == [2, 2, 1]


@pytest.mark.parametrize("mode", ["keyword", "guard"])
def test_non_windows_filter_keeps_one_collection(
    packet: tuple[Path, list[list[str]], list[int]], monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    _root, calls, _outcomes = packet
    monkeypatch.setattr(runner, "sys", SimpleNamespace(**{**vars(sys), "platform": "linux"}))
    assert invoke(keyword="selected" if mode == "keyword" else None, guards=mode == "guard") == 0
    assert len(calls) == 1 and len(files(calls[0])) == 5


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_exact_selection_keeps_its_complete_admission_cohort(
    packet: tuple[Path, list[list[str]], list[int]], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, platform: str,
) -> None:
    root, calls, _outcomes = packet
    monkeypatch.setattr(runner, "sys", SimpleNamespace(**{**vars(sys), "platform": platform}))
    selected = [
        path.relative_to(root).as_posix()
        for path in sorted((root / "tests").glob("test_*.py"))
    ]
    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps({
        "version": 1, "plugin": "alpha", "nodes": [],
        "files": selected, "include_guards": False,
    }), encoding="utf-8")
    assert invoke(selection=selection) == 0
    assert len(calls) == 1 and len(files(calls[0])) == 5
    assert any(argument.startswith("--exact-selection=") for argument in calls[0])
