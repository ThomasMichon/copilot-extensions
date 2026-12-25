"""Regression tests for lazy read dispatch and related-list deduplication (#16479)."""

from __future__ import annotations

import builtins
import subprocess
import sys
from pathlib import Path

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import config_cache
from agent_worktrees import current_roster_entry as entry
from agent_worktrees import git_ops, invocation_project, inventory_read_entry, related, related_cli


@pytest.mark.parametrize("argv", [
    [],
    ["--help"],
    ["repos"],
    ["repos", "add", "demo"],
    ["repos", "list", "--help"],
    ["repos", "list", "--unknown"],
    ["repos", "list", "--class"],
    ["repos", "list", "--type", "--json"],
    ["list"],
    ["list", "--json"],
    ["list", "--passive", "--unknown"],
    ["list", "--passive", "--all-projects"],
    ["list", "--passive", "--agent-bound"],
    ["list", "--passive", "--glance"],
    ["list", "--passive", "--profile-assignment-history"],
    ["list", "--passive", "--passive"],
    ["--project", "", "repos", "list"],
    ["--project", "p", "--project", "q", "related", "list"],
    ["related", "list", "--project", "other", "--json"],
    ["related", "remove", "sibling", "-p", "other"],
    ["related", "list", "--project=other"],
    ["agent-worktrees", "repos", "list"],
])
def test_inventory_selector_declines_without_import_or_path_effects(
    monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    def forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("selector performed an effect")

    with monkeypatch.context() as guarded:
        guarded.setattr(builtins, "open", forbidden)
        guarded.setattr(Path, "cwd", forbidden)
        guarded.setattr(builtins, "__import__", forbidden)
        result = inventory_read_entry.select_inventory_read(argv)
    assert result is None


@pytest.mark.parametrize("argv", [
    ["repos", "list", "--strict", "--json"],
    ["repos", "list", "--class", "worktree", "--json"],
    ["--project", "demo", "repos", "list", "--json"],
    ["related", "list", "--json"],
    ["-p", "demo", "related", "resolve", "other", "--json"],
    ["--project=demo", "list", "--passive", "--json"],
    ["--project", "demo", "list", "--current", "--json"],
    ["list", "--passive", "--json"],
])
def test_inventory_selector_accepts_read_commands_without_effects(
    monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    def forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("selector performed an effect")

    with monkeypatch.context() as guarded:
        guarded.setattr(builtins, "open", forbidden)
        guarded.setattr(Path, "cwd", forbidden)
        guarded.setattr(builtins, "__import__", forbidden)
        selected = inventory_read_entry.select_inventory_read(argv)
    assert callable(selected)


def test_repos_list_and_related_and_passive_list_avoid_importing_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import repos_list_cli, worktrees_client

    saved_main = sys.modules.pop("agent_worktrees.__main__", None)
    original_import = builtins.__import__

    def guard_import(
        name: str,
        globals: dict[str, object] | None = None,
        locals: dict[str, object] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> object:
        if name in {"__main__", "agent_worktrees.__main__"} or "__main__" in (fromlist or ()):
            raise AssertionError(f"fast-path imported {name}")
        return original_import(name, globals, locals, fromlist, level)

    calls: list[tuple[str, object]] = []

    def _record_repos(rest: list[str]) -> int:
        calls.append(("repos", rest))
        return 0

    def _record_related(rest: list[str]) -> int:
        calls.append(("related", rest))
        return 0

    def _record_list(args: object) -> int:
        calls.append(("list", getattr(args, "passive", False)))
        return 0

    monkeypatch.setattr(repos_list_cli, "command", _record_repos)
    monkeypatch.setattr(related_cli, "cmd_related_dispatch", _record_related)
    monkeypatch.setattr(invocation_project, "_resolve_active_project", lambda _: ("demo", None))
    monkeypatch.setattr(worktrees_client, "emit_current", _record_list)

    old_project = cfg.active_project()
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(builtins, "__import__", guard_import)
            for argv in (
                ["repos", "list", "--strict", "--json"],
                ["related", "list", "--json"],
                ["--project", "demo", "list", "--passive", "--json"],
            ):
                runner = entry.select_inventory_read(argv)
                assert runner is not None
                assert runner() == 0
    finally:
        cfg.set_active_project(old_project)
        if saved_main is not None:
            sys.modules["agent_worktrees.__main__"] = saved_main

    assert calls == [
        ("repos", ["--strict", "--json"]),
        ("related", ["list", "--json"]),
        ("list", True),
    ]


def test_related_dispatch_deduplicates_cwd_rev_parse_and_resolve_to_anchor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    anchor = tmp_path / "anchor"
    (anchor / ".git").mkdir(parents=True)
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {anchor / '.git' / 'worktrees' / 'wt'}\n", encoding="utf-8")

    git_calls: list[list[str]] = []

    def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        git_calls.append(list(cmd))
        if "--show-toplevel" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{wt}\n", stderr="")
        if "--git-common-dir" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{anchor / '.git'}\n", stderr="")
        raise AssertionError(f"unexpected git call: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(invocation_project, "_safe_cwd", lambda: wt)
    monkeypatch.setattr(
        invocation_project,
        "_resolve_active_project",
        lambda _: (
            ("demo", None)
            if invocation_project._git_toplevel(wt) == anchor
            else (None, None)
        ),
    )

    with config_cache.cached_load_config_scope():
        top1 = invocation_project._git_toplevel(wt)
        rel_anchor = related_cli._related_anchor([])
        resolved_again = git_ops.resolve_to_anchor(wt)

    assert top1 == anchor
    assert Path(rel_anchor or "") == wt
    assert resolved_again == anchor
    assert sum(1 for c in git_calls if "--show-toplevel" in c) == 1
    assert sum(1 for c in git_calls if "--git-common-dir" in c) == 1


def test_requested_source_anchors_with_explicit_repo_skips_unscoped_plugin_discovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    calls: list[tuple[str, object]] = []

    def fake_source_anchors(base: str, *, installed_anchors: list[str] | None = None) -> list[str]:
        calls.append(("source_anchors", installed_anchors))
        return [base]

    def fake_installed(*, project_root: Path | None = None) -> list[str]:
        calls.append(("installed", project_root))
        return []

    monkeypatch.setattr(related_cli, "_related_config_source_anchors", fake_source_anchors)
    monkeypatch.setattr(related, "installed_plugin_related_anchors", fake_installed)

    anchors = related_cli._requested_source_anchors(["--repo", str(tmp_path)], str(tmp_path))
    assert anchors == [str(tmp_path)]
    assert calls == [
        ("source_anchors", []),
        ("installed", tmp_path),
    ]


def test_related_list_with_explicit_repo_avoids_importing_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import repos

    related.write_related(tmp_path, related.RelatedConfig())
    saved_main = sys.modules.pop("agent_worktrees.__main__", None)
    original_import = builtins.__import__

    def guard_import(
        name: str,
        globals: dict[str, object] | None = None,
        locals: dict[str, object] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> object:
        if name in {"__main__", "agent_worktrees.__main__"} or "__main__" in (fromlist or ()):
            raise AssertionError(f"related --repo path imported {name}")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(related_cli, "_related_config_source_anchors", lambda base, **_: [base])
    monkeypatch.setattr(related, "installed_plugin_related_anchors", lambda **_: [])
    monkeypatch.setattr(repos, "read_registry", lambda **_: repos.ReposRegistry())
    monkeypatch.setattr(invocation_project, "_git_toplevel", lambda _path: None)

    old_project = cfg.active_project()
    cfg.set_active_project(None)
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(builtins, "__import__", guard_import)
            runner = entry.select_inventory_read(["related", "list", "--repo", str(tmp_path), "--json"])
            assert callable(runner)
            assert runner() == 0
    finally:
        cfg.set_active_project(old_project)
        if saved_main is not None:
            sys.modules["agent_worktrees.__main__"] = saved_main
    capsys.readouterr()

