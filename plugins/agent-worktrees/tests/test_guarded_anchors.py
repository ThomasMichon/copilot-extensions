"""Caller-scoped, file-only cross-repository guard facts."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import stat
import sys
from types import ModuleType, SimpleNamespace

import pytest
from collections.abc import Sequence
from contextlib import AbstractContextManager
from agent_worktrees import repos
from agent_worktrees.repos_registry_reader import RepositoryResolutionError
from agent_worktrees.status_segment_cache import _StatusSegmentCache
from typing import TypeVar, Any, BinaryIO, Callable, IO, Iterator, NoReturn, cast

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"




_T = TypeVar("_T")
_U = TypeVar("_U")

def _append_result(values: list[_T], value: _T, result: _U) -> _U:
    values.append(value)
    return result

def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _repo(path: Path, *, bare: bool=False) -> Path:
    git = path if bare else path / ".git"
    git.mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "objects").mkdir()
    (git / "refs").mkdir()
    return path


def _snapshot(reader: ModuleType, caller: Path, registry: Path, roots: Sequence[dict[str, Any]]=()) -> dict[str, Any]:
    return {
        "schema": "agent-worktrees.guarded-anchors", "version": 1,
        "source_root": reader.canonical(caller),
        "source_identity": reader.repository_identity(caller),
        "registry_root": reader.canonical(registry),
        "inventory_authority": "complete",
        "generation": "synthetic-generation",
        "roots": list(roots),
    }


def test_missing_map_is_unavailable_not_complete_empty(tmp_path: Path) -> None:
    reader = _load("guarded_anchor_map")
    caller = _repo(tmp_path / "caller")
    registry = tmp_path / "registry"
    assert reader.read_map(caller, registry).status == "missing"
    path = reader.map_path(caller, registry)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_snapshot(reader, caller, registry)))
    result = reader.read_map(caller, registry)
    assert result.status == "ready" and result.roots == []
    assert result.anchor_inventory is None


@pytest.mark.parametrize("damage", [
    "status", "parser", "row", "count", "shared-count", "surrogate-row", "surrogate-observation",
])
def test_invalid_anchor_inventory_does_not_discard_confirmed_roots(tmp_path: Path, damage: str) -> None:
    reader = _load("guarded_anchor_map")
    caller = _repo(tmp_path / "caller")
    target = _repo(tmp_path / "target")
    registry = tmp_path / "registry"
    root = {
        "name": "target", "delegate": "agent-bridge", "path": reader.canonical(target),
        "identity": reader.repository_identity(target),
    }
    inventory = reader.unavailable_anchor_inventory("synthetic")
    if damage == "status":
        inventory["status"] = []
    elif damage == "parser":
        inventory["observations"] = [{
            "source": "repos.yaml", "parser": [], "status": "observed", "reason": "",
        }]
    elif damage == "row":
        inventory["rows"] = [{"name": "target", "path": "\0"}]
    elif damage == "surrogate-row":
        inventory["rows"] = [{"name": "target", "path": "/source/\ud800"}]
    elif damage == "surrogate-observation":
        inventory["observations"] = [{
            "source": "\ud800", "parser": "pyyaml", "status": "observed", "reason": "",
        }]
    else:
        count = reader.MAX_ROOTS + (damage == "count")
        inventory["rows"] = [{"name": "target", "path": "/source/target"}] * count
    value = _snapshot(reader, caller, registry, [root])
    value["anchor_inventory"] = inventory
    path = reader.map_path(caller, registry)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    result = reader.read_map(caller, registry)
    assert result.status == "ready" and result.roots == [root]
    assert result.anchor_inventory["status"] == "unavailable"
    assert result.anchor_inventory["reason"] == "invalid-anchor-inventory"


def test_anchor_inventory_ignores_unknown_fields_before_publication() -> None:
    reader = _load("guarded_anchor_map")
    value = {
        "version": 1, "status": "observed", "qualification": "managed-observation",
        "rows": [],
        "observations": [
            {"source": name, "parser": "pyyaml", "status": "observed", "reason": ""}
            for name in ("projects.yaml", "repos.yaml")
        ],
        "unknown": "\ud800",
    }
    result = reader.read_anchor_inventory(value)
    assert result["status"] == "observed"
    assert "unknown" not in result
    assert json.dumps(result, ensure_ascii=False).encode("utf-8")


def test_git_marker_probe_failure_cannot_fall_back_to_parent_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _load("guarded_anchor_map")
    parent = _repo(tmp_path / "parent")
    nested = _repo(parent / "nested")
    marker = nested / ".git"
    original_stat, original_lstat = Path.stat, Path.lstat

    def unavailable(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if path == marker:
            raise PermissionError("synthetic unreadable Git marker")
        return original_stat(path, *args, **kwargs)

    def unavailable_lstat(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if path == marker:
            raise PermissionError("synthetic unreadable Git marker")
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", unavailable)
    monkeypatch.setattr(Path, "lstat", unavailable_lstat)
    assert reader.repository_identity(nested / "new.txt") is None
    monkeypatch.setattr(Path, "stat", original_stat)
    monkeypatch.setattr(Path, "lstat", original_lstat)
    assert reader.repository_identity(nested / "new.txt")["root"] == reader.canonical(nested)


@pytest.mark.parametrize("missing", ["objects", "refs"])
def test_repository_identity_requires_common_git_metadata(tmp_path: Path, missing: str) -> None:
    reader = _load("guarded_anchor_map")
    caller = _repo(tmp_path / "caller")
    (caller / ".git" / missing).rmdir()
    assert reader.repository_identity(caller / "new.txt") is None
    (caller / ".git" / missing).mkdir()
    assert reader.repository_identity(caller / "new.txt")["root"] == reader.canonical(caller)


@pytest.mark.parametrize("missing", ["HEAD", "objects", "refs"])
def test_repository_probe_observes_failed_and_successful_dependencies(tmp_path: Path, missing: str) -> None:
    reader = _load("guarded_anchor_map")
    caller = _repo(tmp_path / "caller")
    target = caller / ".git" / missing
    observed: list[Path] = []
    assert reader.repository_identity(caller, observe=observed.append)
    assert caller in observed and target in observed
    if target.is_dir():
        target.rmdir()
    else:
        target.unlink()
    observed.clear()
    assert reader.repository_identity(caller, observe=observed.append) is None
    assert target in observed


def test_map_validation_does_not_probe_inventory_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _load("guarded_anchor_map")
    caller = _repo(tmp_path / "caller")
    registry = tmp_path / "registry"
    roots: list[dict[str, Any]] = []
    for index in range(20):
        target = os.path.normcase(os.path.abspath(tmp_path / f"unrelated-{index}"))
        roots.append({
            "name": f"target-{index}", "delegate": "agent-bridge", "path": target,
            "registered_path": target + "-alias", "locus": None,
            "identity": {"root": target, "git_dir": target + os.sep + ".git", "common_dir": target + os.sep + ".git"},
        })
    path = reader.map_path(caller, registry)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_snapshot(reader, caller, registry, roots)))
    original = os.path.realpath

    def no_inventory_probe(value: str, *args: Any, **kwargs: Any) -> str:
        assert not any(os.fspath(value).startswith(row["path"]) for row in roots), "inventory filesystem traversal"
        return original(value, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", no_inventory_probe)
    assert reader.read_map(caller, registry).status == "ready"


@pytest.mark.parametrize("damage", ["unreadable", "nonregular"])
def test_linked_common_directory_probe_failure_cannot_publish_local_git_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str) -> None:
    reader = _load("guarded_anchor_map")
    anchor = _repo(tmp_path / "anchor", bare=True)
    gitdir = anchor / "worktrees" / "linked"
    gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/main\n")
    common = gitdir / "commondir"
    common.write_text("../..\n")
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").write_text(f"gitdir: {gitdir}\n")
    original_stat, original_lstat = Path.stat, Path.lstat

    def unavailable(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if path == common:
            raise PermissionError("synthetic unreadable common-directory marker")
        return original_stat(path, *args, **kwargs)

    def unavailable_lstat(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if path == common:
            raise PermissionError("synthetic unreadable common-directory marker")
        return original_lstat(path, *args, **kwargs)

    if damage == "unreadable":
        monkeypatch.setattr(Path, "stat", unavailable)
        monkeypatch.setattr(Path, "lstat", unavailable_lstat)
    else:
        common.unlink()
        common.mkdir()
    assert reader.repository_identity(linked / "new.txt") is None
    monkeypatch.setattr(Path, "stat", original_stat)
    monkeypatch.setattr(Path, "lstat", original_lstat)
    if damage == "nonregular":
        common.rmdir()
        common.write_text("../..\n")
    assert reader.repository_identity(linked / "new.txt")["common_dir"] == reader.canonical(anchor)


def test_map_reader_and_bounded_writer_complete_during_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    import threading

    from agent_worktrees import tracking

    reader = _load("guarded_anchor_map")
    caller = _repo(tmp_path / "caller")
    registry = tmp_path / "registry"
    path = reader.map_path(caller, registry)
    path.parent.mkdir(parents=True)
    snapshot = _snapshot(reader, caller, registry)
    path.write_text(json.dumps(snapshot))
    original_open = reader._open_map
    original_replace = os.replace
    attempted = threading.Event()
    writes = []

    def observe_replace(source: Path, destination: Path) -> None:
        attempted.set()
        return original_replace(source, destination)

    def publish_while_open(selected: Path) -> BinaryIO:
        stream = original_open(selected)
        if selected == path:
            try:
                writes.append(workers.submit(
                    tracking._atomic_write, path,
                    json.dumps({**snapshot, "generation": "next"}),
                ))
                assert attempted.wait(timeout=5)
            except BaseException:
                stream.close()
                raise
        return cast(BinaryIO, stream)

    monkeypatch.setattr(getattr(tracking, "os"), "replace", observe_replace)
    monkeypatch.setattr(reader, "_open_map", publish_while_open)
    with ThreadPoolExecutor(max_workers=1) as workers:
        result = reader.read_map(caller, registry)
        assert result.status == "ready", result.reason
        assert len(writes) == 1
        writes[0].result(timeout=5)
    assert json.loads(path.read_text())["generation"] == "next"


@pytest.mark.parametrize("damage", ["json", "scope", "version", "incomplete", "row"])
def test_unusable_map_fails_open_without_acquisition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str) -> None:
    guard = _load("cross_repo_guard")
    reader = _load("guarded_anchor_map")
    caller = _repo(tmp_path / "caller")
    registry = tmp_path / ".agent-worktrees"
    path = reader.map_path(caller, registry)
    path.parent.mkdir(parents=True)
    data = _snapshot(reader, caller, registry)
    if damage == "scope":
        data["source_root"] = reader.canonical(tmp_path / "foreign")
    elif damage == "version":
        data["version"] = 99
    elif damage == "incomplete":
        data["inventory_authority"] = "partial"
    elif damage == "row":
        data["roots"] = [{"name": "target"}]
    path.write_text("{" if damage == "json" else json.dumps(data))
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("hook spawned"))
    assert guard.decide({
        "toolName": "edit", "cwd": str(caller), "toolArgs": {"path": "new.txt"},
    }, env={}, home=tmp_path) is None
    assert reader.read_map(caller, registry).status == "unusable"


def test_repository_identity_is_nearest_and_resolves_common_directory(tmp_path: Path) -> None:
    reader = _load("guarded_anchor_map")
    anchor = _repo(tmp_path / "anchor", bare=True)
    linked = tmp_path / "linked"
    linked.mkdir()
    gitdir = anchor / "worktrees" / "branch"
    gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/branch\n")
    (gitdir / "commondir").write_text("../..\n")
    (linked / ".git").write_text(f"gitdir: {gitdir}\n")
    identity = reader.repository_identity(linked / "not-yet-created" / "new.txt")
    assert identity["root"] == reader.canonical(linked)
    assert identity["common_dir"] == reader.canonical(anchor)
    nested = _repo(linked / "nested")
    assert reader.repository_identity(nested / "file")["root"] == reader.canonical(nested)
    assert reader.repository_identity(anchor)["common_dir"] == reader.canonical(anchor)


def test_git_pointer_path_spaces_are_preserved(tmp_path: Path) -> None:
    reader = _load("guarded_anchor_map")
    base = Path("\\\\?\\" + str(tmp_path)) if os.name == "nt" else tmp_path
    anchor = _repo(base / "anchor with suffix ", bare=True)
    linked = base / "linked"
    linked.mkdir()
    gitdir = anchor / "worktrees" / "branch with suffix "
    gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/branch\n")
    (gitdir / "commondir").write_text(str(anchor) + "\n")
    marker = linked / ".git"
    marker.write_text(f"gitdir: {gitdir}\n")
    assert reader._text(marker) == f"gitdir: {gitdir}"
    identity = reader.repository_identity(linked / "new")
    assert identity is not None
    assert identity["git_dir"] == reader.canonical(gitdir)
    assert identity["common_dir"] == reader.canonical(anchor)


def test_native_and_resident_share_file_only_decisions_and_live_controls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import __main__ as main
    from agent_worktrees import related, registry_paths, repos

    guard = _load("cross_repo_guard")
    reader = _load("guarded_anchor_map")
    caller = _repo(tmp_path / "caller")
    target = _repo(tmp_path / "target")
    registry = tmp_path / ".agent-worktrees"
    row = {
        "name": "target", "delegate": "agent-bridge", "path": str(target),
        "locus": {"preferred": "local"}, "identity": reader.repository_identity(target),
    }
    path = reader.map_path(caller, registry)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_snapshot(reader, caller, registry, [row])))
    payload = {"toolName": "edit", "cwd": str(caller), "toolArgs": {"path": str(target / "new")}}
    monkeypatch.setattr(registry_paths, "registry_root", lambda *a: registry)
    monkeypatch.setattr(repos, "read_registry", lambda **k: pytest.fail("hook read registry"))
    monkeypatch.setattr(related, "installed_plugin_related_anchors", lambda: pytest.fail("hook read plugins"))
    monkeypatch.setattr(related, "list_related_grafted", lambda *a: pytest.fail("hook read topology"))
    policy = main._ResidentHookPolicy(SimpleNamespace(  # type: ignore[arg-type]
        _merge_pre_decisions=lambda before, decision: {**before, **decision},
    ))
    monkeypatch.setattr(policy, "_module", lambda name: guard if name == "cross_repo_guard.py" else None)
    assert guard.decide(payload, env={}, home=tmp_path)["permissionDecision"] == "deny"
    assert policy.guarded_roots(str(caller)) == [row]
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    assert policy.pre(payload)["permissionDecision"] == "deny"
    monkeypatch.setattr(main, "_activate_project_for_path", lambda *a, **k: pytest.fail("pre activated project"))
    assert main._resident_hook_decision(
        "preToolUse", payload, segment_cache=cast(_StatusSegmentCache, None), policy=policy,
    )["permissionDecision"] == "deny"
    monkeypatch.setenv("CROSS_REPO_GUARD", "off")
    assert policy.pre(payload) == {}
    monkeypatch.delenv("CROSS_REPO_GUARD")
    (registry / "allow-edits.json").write_text(json.dumps({
        "grants": {"target": {"expires_at_ms": 1e15}},
    }))
    assert policy.pre(payload) == {}
    (registry / "allow-edits.json").write_text(json.dumps({
        "grants": {"target": {"expires_at_ms": 1}},
    }))
    assert policy.pre(payload)["permissionDecision"] == "deny"


def test_nested_repository_does_not_inherit_parent_guard(tmp_path: Path) -> None:
    reader = _load("guarded_anchor_map")
    guard = _load("cross_repo_guard")
    target = _repo(tmp_path / "target")
    nested = _repo(target / "nested")
    row = {
        "name": "target", "delegate": "agent-bridge", "path": str(target),
        "locus": None, "identity": reader.repository_identity(target),
    }
    for path, denied in [(target / "new", True), (nested / "new", False)]:
        result = guard.decide({
            "toolName": "edit", "cwd": str(tmp_path), "toolArgs": {"path": str(path)},
        }, home=tmp_path, env={}, guarded_roots=[row])
        assert bool(result) is denied


@pytest.mark.parametrize("tool,args", [
    ("edit", {"path": "new.txt"}),
    ("powershell", {"command": "git commit -m first; git commit -m second"}),
    ("powershell", {"command": "git -C . commit -m first; git -C . commit -m second"}),
])
def test_target_identity_resolution_is_event_local_not_inventory_sized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, args: dict[str, Any]) -> None:
    guard = _load("cross_repo_guard")
    target = _repo(tmp_path / "guarded")
    outside = _repo(tmp_path / "outside")
    row = {
        "name": "target", "delegate": "agent-bridge", "path": str(target),
        "identity": guard._guard_map.repository_identity(target),
    }
    original = guard._guard_map.repository_identity
    observed: list[Path] = []

    def observe(path: Path) -> dict[str, str] | None:
        observed.append(path)
        return cast(dict[str, str] | None, original(path))

    monkeypatch.setattr(guard._guard_map, "repository_identity", observe)
    roots = [{**row, "name": f"target-{index}"} for index in range(20)]
    for event in range(2):
        assert guard.evaluate(tool, args, str(outside), roots) is None
        assert len(observed) == event + 1


@pytest.mark.parametrize("kind", ["anchor", "linked", "nested"])
@pytest.mark.parametrize("relative", [False, True])
def test_literal_git_directory_uses_repository_identity(tmp_path: Path, kind: str, relative: bool) -> None:
    guard = _load("cross_repo_guard")
    anchor = _repo(tmp_path / "guarded space")
    target = anchor
    if kind == "nested":
        target = _repo(anchor / "nested space")
    elif kind == "linked":
        target = tmp_path / "linked space"
        target.mkdir()
        gitdir = anchor / ".git" / "worktrees" / "linked"
        gitdir.mkdir(parents=True)
        (gitdir / "HEAD").write_text("ref: refs/heads/main\n")
        (gitdir / "commondir").write_text("../..\n")
        (target / ".git").write_text(f"gitdir: {gitdir}\n")
    row = {
        "name": "target", "delegate": "agent-bridge", "path": str(anchor),
        "identity": guard._guard_map.repository_identity(anchor),
    }
    raw = os.path.relpath(target, tmp_path) if relative else str(target)
    repeated = "-C . " if relative else ""

    result = guard.decide({
        "toolName": "powershell", "cwd": str(tmp_path),
        "toolArgs": {"command": f"git -C '{raw}' {repeated}commit -m new"},
    }, home=tmp_path, env={}, guarded_roots=[row])

    assert bool(result) is (kind != "nested")


@pytest.mark.parametrize("guarded_target", [False, True])
@pytest.mark.parametrize("explicit_directory", [False, True])
def test_git_message_directory_option_is_not_a_write_target(tmp_path: Path, guarded_target: bool, explicit_directory: bool) -> None:
    guard = _load("cross_repo_guard")
    anchor = _repo(tmp_path / "guarded")
    outside = _repo(tmp_path / "outside")
    target, mentioned = (anchor, outside) if guarded_target else (outside, anchor)
    row = {
        "name": "target", "delegate": "agent-bridge", "path": str(anchor),
        "identity": guard._guard_map.repository_identity(anchor),
    }
    directory = f"-C '{target}' " if explicit_directory else ""
    command = f'git {directory}commit -m "note -C {mentioned}"'

    result = guard.decide({
        "toolName": "powershell", "cwd": str(target),
        "toolArgs": {"command": command},
    }, home=tmp_path, env={}, guarded_roots=[row])

    assert bool(result) is guarded_target


@pytest.mark.parametrize("options", [
    "--literal-pathspecs",
    "--literal-pathspecs -C '{target}'",
    "-C '{target}' --literal-pathspecs",
    "-c core.quotePath=false -C '{target}'",
    "-C '{target}' -c core.quotePath=false",
    "--namespace test -C '{target}'",
])
@pytest.mark.parametrize("guarded_target", [False, True])
@pytest.mark.parametrize("subcommand", ["rm tracked.txt", "commit -m new"])
def test_git_global_options_preserve_write_repository(tmp_path: Path, options: str, guarded_target: bool, subcommand: str) -> None:
    guard = _load("cross_repo_guard")
    anchor = _repo(tmp_path / "guarded")
    outside = _repo(tmp_path / "outside")
    target = anchor if guarded_target else outside
    row = {
        "name": "target", "delegate": "agent-bridge", "path": str(anchor),
        "identity": guard._guard_map.repository_identity(anchor),
    }

    result = guard.decide({
        "toolName": "powershell", "cwd": str(outside if "{target}" in options else target),
        "toolArgs": {"command": f"git {options.format(target=target)} {subcommand}"},
    }, home=tmp_path, env={}, guarded_roots=[row])

    assert bool(result) is guarded_target


def test_git_global_options_read_does_not_acquire_guard_facts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guard = _load("cross_repo_guard")
    monkeypatch.setattr(
        guard._guard_map, "repository_identity",
        lambda *args: pytest.fail("read-only Git must not acquire repository identity"),
    )
    assert guard.decide({
        "toolName": "powershell", "cwd": str(tmp_path),
        "toolArgs": {"command": "git -c core.quotePath=false --literal-pathspecs log -1"},
    }, home=tmp_path, env={}) is None


@pytest.mark.parametrize("subcommand", ["status", "log", "diff", "show", "rev-parse", "merge-base", "fetch"])
def test_same_name_alias_cannot_turn_git_read_into_guarded_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subcommand: str) -> None:
    guard = _load("cross_repo_guard")
    monkeypatch.setattr(
        guard._guard_map, "repository_identity",
        lambda *args: pytest.fail("built-in Git read must not acquire guard facts"),
    )
    assert guard.decide({
        "toolName": "powershell", "cwd": str(tmp_path),
        "toolArgs": {"command": f"git -c alias.{subcommand}=commit {subcommand}"},
    }, home=tmp_path, env={}) is None


@pytest.mark.parametrize("option", ["--work-tree '{outside}'", "--work-tree='{outside}'"])
@pytest.mark.parametrize("guarded_repository", [False, True])
def test_worktree_override_preserves_git_index_repository(tmp_path: Path, option: str, guarded_repository: bool) -> None:
    guard = _load("cross_repo_guard")
    anchor = _repo(tmp_path / "guarded")
    outside = _repo(tmp_path / "outside")
    row = {
        "name": "target", "delegate": "agent-bridge", "path": str(anchor),
        "identity": guard._guard_map.repository_identity(anchor),
    }

    result = guard.decide({
        "toolName": "powershell", "cwd": str(anchor if guarded_repository else outside),
        "toolArgs": {"command": f"git {option.format(outside=outside)} rm tracked.txt"},
    }, home=tmp_path, env={}, guarded_roots=[row])

    assert bool(result) is guarded_repository


@pytest.mark.parametrize("command", [
    "git commit-tree HEAD",
    "git checkout-index -a",
    "git cherry-pick HEAD",
    "git merge-base HEAD HEAD",
    "git -c alias.commit=status commit -m new",
    "git -calias.commit=status commit -m new",
    "git --config-env=alias.commit=COMMAND_VALUE commit -m new",
    "git -c alias.save=commit save -m new",
])
@pytest.mark.parametrize("guarded_repository", [False, True])
def test_git_dashed_writes_and_builtin_alias_names_preserve_guard(tmp_path: Path, command: str, guarded_repository: bool) -> None:
    guard = _load("cross_repo_guard")
    anchor = _repo(tmp_path / "guarded")
    outside = _repo(tmp_path / "outside")
    row = {
        "name": "target", "delegate": "agent-bridge", "path": str(anchor),
        "identity": guard._guard_map.repository_identity(anchor),
    }

    result = guard.decide({
        "toolName": "powershell", "cwd": str(anchor if guarded_repository else outside),
        "toolArgs": {"command": command},
    }, home=tmp_path, env={}, guarded_roots=[row])

    assert bool(result) is (guarded_repository and "merge-base" not in command)


@pytest.mark.parametrize("subcommand,writes_worktree", [
    ("commit -m new", False),
    ("add tracked.txt", False),
    ("checkout -- tracked.txt", True),
])
def test_repository_only_git_operation_does_not_write_explicit_worktree(
    tmp_path: Path, subcommand: str, writes_worktree: bool,
) -> None:
    guard = _load("cross_repo_guard")
    anchor = _repo(tmp_path / "guarded")
    outside = _repo(tmp_path / "outside")
    row = {
        "name": "target", "delegate": "agent-bridge", "path": str(anchor),
        "identity": guard._guard_map.repository_identity(anchor),
    }

    result = guard.decide({
        "toolName": "powershell", "cwd": str(outside),
        "toolArgs": {"command": (
            f"git --git-dir '{outside / '.git'}' --work-tree '{anchor}' {subcommand}"
        )},
    }, home=tmp_path, env={}, guarded_roots=[row])

    assert bool(result) is writes_worktree


@pytest.mark.parametrize("guarded_target", [False, True])
@pytest.mark.parametrize("option", ["--git-dir .git", "--git-dir=.git"])
def test_relative_git_directory_resolves_after_final_cwd(
    tmp_path: Path, guarded_target: bool, option: str,
) -> None:
    guard = _load("cross_repo_guard")
    anchor = _repo(tmp_path / "guarded")
    outside = _repo(tmp_path / "outside")
    target, cwd = (anchor, outside) if guarded_target else (outside, anchor)
    row = {
        "name": "target", "delegate": "agent-bridge", "path": str(anchor),
        "identity": guard._guard_map.repository_identity(anchor),
    }

    result = guard.decide({
        "toolName": "powershell", "cwd": str(cwd),
        "toolArgs": {"command": f"git {option} -C '{target}' commit -m new"},
    }, home=tmp_path, env={}, guarded_roots=[row])

    assert bool(result) is guarded_target


@pytest.mark.parametrize("guarded_target", [False, True])
def test_relative_worktree_resolves_after_final_cwd(tmp_path: Path, guarded_target: bool) -> None:
    guard = _load("cross_repo_guard")
    anchor = _repo(tmp_path / "guarded")
    outside = _repo(tmp_path / "outside")
    target, cwd = (anchor, outside) if guarded_target else (outside, anchor)
    row = {
        "name": "target", "delegate": "agent-bridge", "path": str(anchor),
        "identity": guard._guard_map.repository_identity(anchor),
    }

    result = guard.decide({
        "toolName": "powershell", "cwd": str(cwd),
        "toolArgs": {"command": (
            f"git --git-dir '{outside / '.git'}' --work-tree . -C '{target}' checkout -- tracked.txt"
        )},
    }, home=tmp_path, env={}, guarded_roots=[row])

    assert bool(result) is guarded_target


def test_git_native_relative_overrides_match_parser_targets(tmp_path: Path) -> None:
    import shutil

    git = shutil.which("git")
    if git is None:
        pytest.skip("Git is unavailable for the native argument contract")
    guard = _load("cross_repo_guard")
    source = _repo(tmp_path / "source")
    target = _repo(tmp_path / "target space")
    result = subprocess.run(
        [git, "--git-dir", ".git", "--work-tree", ".", "-C", str(target),
         "rev-parse", "--absolute-git-dir", "--show-toplevel"],
        cwd=source, capture_output=True, text=True, check=True, timeout=10,
        env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    _command, _args, targets, _overridden = guard._shell_helpers().git_invocation(
        f"git --git-dir .git --work-tree . -C '{target}' rev-parse",
        str(source), "powershell",
    )

    assert [guard._guard_map.canonical(path) for path in result.stdout.splitlines()] == [
        guard._guard_map.canonical(path) for _kind, path in targets
    ]


def test_map_scope_does_not_borrow_other_installation(tmp_path: Path) -> None:
    reader = _load("guarded_anchor_map")
    caller = _repo(tmp_path / "caller")
    first, second = tmp_path / "first", tmp_path / "second"
    path = reader.map_path(caller, first)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_snapshot(reader, caller, first)))
    assert reader.read_map(caller, second).status == "missing"
    foreign = reader.map_path(caller, second)
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(path.read_bytes())
    assert reader.read_map(caller, second).status == "unusable"


def test_legacy_agent_home_selects_map_and_grants_without_borrowing_real_home(tmp_path: Path) -> None:
    guard = _load("cross_repo_guard")
    reader = _load("guarded_anchor_map")
    caller = _repo(tmp_path / "caller")
    target = _repo(tmp_path / "target")
    real_home, sandbox = tmp_path / "real", tmp_path / "sandbox"
    row = {
        "name": "target", "delegate": "agent-bridge", "path": str(target),
        "identity": reader.repository_identity(target), "locus": None,
    }
    for home in (real_home, sandbox):
        registry = home / ".agent-worktrees"
        path = reader.map_path(caller, registry)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(_snapshot(reader, caller, registry, [row])))
    payload = {"toolName": "edit", "cwd": str(caller), "toolArgs": {"path": str(target / "new")}}
    environment = {"AGENT_HOME": str(sandbox)}
    grant = json.dumps({"grants": {"target": {"expires_at_ms": 1e15}}})
    (real_home / ".agent-worktrees" / "allow-edits.json").write_text(grant)
    assert guard.decide(payload, env=environment, home=real_home)["permissionDecision"] == "deny"
    (sandbox / ".agent-worktrees" / "allow-edits.json").write_text(grant)
    assert guard.decide(payload, env=environment, home=real_home) is None
    (sandbox / ".agent-worktrees" / "allow-edits.json").unlink()
    reader.map_path(caller, sandbox / ".agent-worktrees").unlink()
    assert guard.decide(payload, env=environment, home=real_home) is None


@pytest.fixture
def producer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from dropin_registry import ScanAuthority
    from agent_worktrees import config, guarded_anchors as producer, related, related_acquisition, repos
    from agent_worktrees.acquisition_report import AcquisitionReport, SourceObservation
    from agent_worktrees.repos_registry_transaction import revision

    reader = _load("guarded_anchor_map")
    callers = [_repo(tmp_path / name) for name in ("first", "second")]
    target = _repo(tmp_path / "target")
    root = tmp_path / "registry"
    paths = dict(zip(("first", "second", "target"), [*callers, target]))
    entries = {
        name: repos.RepoEntry(name=name, paths={repos._current_platform(): str(path)})
        for name, path in paths.items()
    }
    registry = repos.ReposRegistry(repos=entries, _baseline=(
        str((root / "repos.yaml").resolve()), revision(None),
    ))
    monkeypatch.setattr(producer, "read_registry", lambda *a, **k: registry)
    registered_entry_root = repos.registered_entry_root
    monkeypatch.setattr(repos, "registered_entry_root", lambda entry: paths[entry.name])
    configurations: list[str] = []
    monkeypatch.setattr(config, "load_config", lambda *a, **k: _append_result(configurations, k["project"], k))
    monkeypatch.setattr(config, "project_dir", lambda name: root / name)
    monkeypatch.setattr(producer, "resolve_active_plugins", lambda **k: k)
    observation = SourceObservation("synthetic", "related-file", ScanAuthority.COMPLETE)

    def sources(caller: str, **kwargs: Any) -> AcquisitionReport[list[str]]:
        assert kwargs["activation_report"]["project_root"] == Path(caller)
        assert kwargs["activation_report"]["home"] == config._home()
        assert kwargs["configuration"]["project"] == Path(caller).name
        return AcquisitionReport("sources", [caller], (observation,))

    monkeypatch.setattr(related_acquisition, "_related_config_source_anchors_report", sources)
    related_values = {"first": {"target": related.RelatedEntry(
        name="target", delegate="agent-bridge",
    )}, "second": {}}
    monkeypatch.setattr(related_acquisition, "read_related_grafted_report", lambda sources: AcquisitionReport(
        "related", related.RelatedConfig(related=related_values[Path(sources[0]).name]), (observation,),
    ))
    return SimpleNamespace(
        module=producer, root=root, callers=callers, target=target,
        reader=reader, related=related_values, configurations=configurations, registry=registry,
        registered_entry_root=registered_entry_root,
    )


@pytest.mark.parametrize("json_registry", [False, True], ids=["yaml", "json"])
def test_original_anchor_inventory_uses_original_files_and_managed_project_refresh(
    producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, json_registry: bool,
) -> None:
    from agent_worktrees.repos_registry_transaction import revision

    p = producer
    p.root.mkdir()
    source = p.root / "repos.yaml"
    if json_registry:
        source.write_text(json.dumps({"repos": {
            "target": {"class": "worktree", "windows": "C:\\Source\\target", "linux": "/source/\U0001f4c4"},
            "knowledge": {"class": "knowledge", "linux": "/source/knowledge"},
        }}, ensure_ascii=False), encoding="utf-8")
    else:
        source.write_text(
            'repos:\n  target:\n    class: worktree\n'
            '    windows: "C:\\\\Source\\\\target"\n    linux: /source/\U0001f4c4\n'
            '  knowledge:\n    class: knowledge\n    linux: /source/knowledge\n',
            encoding="utf-8",
        )
    p.registry._baseline = (str(source.resolve()), revision(source.read_bytes()))
    projects = p.root / "projects.yaml"
    projects.write_text('{"projects": {}}\n' if json_registry else "projects: {}\n", encoding="utf-8")
    p.module.refresh(p.callers, registry_root=p.root)
    before = p.reader.read_map(p.callers[0], p.root)
    assert before.anchor_inventory["status"] == "observed"
    assert before.anchor_inventory["rows"] == [
        {"name": "target", "path": "C:\\Source\\target"},
        {"name": "target", "path": "/source/\U0001f4c4"},
    ]
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *args, **kwargs: p.root)
    p.module.managed_write(lambda: projects.write_text(
        "projects:\n  target:\n    base_repo: true\n", encoding="utf-8",
    ))
    after = p.reader.read_map(p.callers[0], p.root)
    assert after.status == "ready" and after.roots == before.roots
    assert after.anchor_inventory["status"] == "observed"
    assert after.anchor_inventory["rows"] == []
    projects.unlink()
    p.module.refresh(p.callers, registry_root=p.root)
    unavailable = p.reader.read_map(p.callers[0], p.root)
    assert unavailable.status == "ready" and unavailable.roots == before.roots
    assert unavailable.anchor_inventory["status"] == "unavailable"
    assert unavailable.anchor_inventory["rows"] == before.anchor_inventory["rows"]


def test_anchor_inventory_byte_bound_preserves_existing_publication(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    p = producer
    p.module.refresh(p.callers, registry_root=p.root)
    path = p.reader.map_path(p.callers[0], p.root)
    value = json.loads(path.read_text(encoding="utf-8"))
    value.pop("anchor_inventory")
    monkeypatch.setattr(p.reader, "MAX_BYTES", len(json.dumps(value, ensure_ascii=False).encode("utf-8")) + 64)
    monkeypatch.setattr(p.module, "_reader", lambda: p.reader)
    p.module.refresh([p.callers[0]], registry_root=p.root, include_prepared=False)
    result = p.reader.read_map(p.callers[0], p.root)
    assert result.status == "ready" and result.roots == value["roots"]
    assert result.anchor_inventory is None
    assert path.stat().st_size <= p.reader.MAX_BYTES


def test_unencodable_original_inventory_preserves_confirmed_roots(producer: SimpleNamespace) -> None:
    from agent_worktrees.repos_registry_transaction import revision

    p = producer
    p.root.mkdir()
    source = p.root / "repos.yaml"
    source.write_text(
        'repos:\n  target:\n    class: worktree\n    linux: "/source/\\uD800"\n',
        encoding="utf-8",
    )
    p.registry._baseline = (str(source.resolve()), revision(source.read_bytes()))
    (p.root / "projects.yaml").write_text("projects: {}\n", encoding="utf-8")
    assert p.module.refresh(p.callers, registry_root=p.root)["published"] == 2
    result = p.reader.read_map(p.callers[0], p.root)
    assert result.status == "ready" and result.roots[0]["name"] == "target"
    assert result.anchor_inventory["status"] == "unavailable"
    assert result.anchor_inventory["reason"] == "invalid-anchor-inventory"


def test_producer_keeps_directional_callers_and_withdraws_removed_policy(producer: SimpleNamespace) -> None:
    p = producer
    assert p.module.refresh(p.callers, registry_root=p.root)["published"] == 2
    assert p.reader.read_map(p.callers[0], p.root).roots[0]["name"] == "target"
    assert p.reader.read_map(p.callers[1], p.root).roots == []
    p.related["first"].clear()
    p.module.refresh(registry_root=p.root)
    assert p.reader.read_map(p.callers[0], p.root).roots == []
    data = json.loads(p.reader.map_path(p.callers[0], p.root).read_bytes())
    assert data["qualification"] == "managed-observation"
    assert "source_revision" not in data  # No invented stable owner-input proof.


@pytest.mark.parametrize(("posture", "reason"), [
    ("base", ""),
    ("worktree", "is a shared anchor"),
    ("reference", "is registered read-only"),
    ("elevated", "requires an elevated execution venue"),
])
def test_machine_wide_delegation_is_relative_to_registered_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, posture: str, reason: str,
) -> None:
    from dropin_registry import ScanAuthority

    from agent_worktrees import config, guarded_anchors, installer, related, related_acquisition
    from agent_worktrees.acquisition_report import AcquisitionReport, SourceObservation

    root = tmp_path / ".agent-worktrees"
    root.mkdir()
    product = _repo(tmp_path / "product")
    harness = _repo(tmp_path / "harness")
    other = _repo(tmp_path / "other")
    caller = product
    if posture == "worktree":
        caller = tmp_path / "linked"
        caller.mkdir()
        gitdir = product / ".git" / "worktrees" / "branch"
        gitdir.mkdir(parents=True)
        (gitdir / "HEAD").write_text("ref: refs/heads/branch\n", encoding="utf-8")
        (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
        (caller / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")

    paths = {"product": product, "product-alias": product, "harness": harness, "other": other}
    (root / "repos.yaml").write_text(json.dumps({"repos": {
        name: {
            "class": ("reference" if posture == "reference" else "worktree") if name == "product" else "singleton",
            repos._current_platform(): str(path),
        }
        for name, path in paths.items()
    }}), encoding="utf-8")
    (root / "projects.yaml").write_text(json.dumps({"projects": {
        "product": {"base_repo": posture != "worktree", "elevated": posture == "elevated"},
    }}), encoding="utf-8")
    (root / "related.yaml").write_text(
        "related:\n"
        "  product:\n    delegate: {via: agent-codespaces}\n"
        "  product-alias:\n    delegate: {via: agent-bridge}\n"
        "  other:\n    delegate: {via: agent-containers}\n",
        encoding="utf-8",
    )
    machine_source = related.config_contribution_anchor(root, "machine", directory_form=True)
    source = AcquisitionReport("sources", [machine_source], (
        SourceObservation(str(root), "related-source-order", ScanAuthority.COMPLETE),
    ))
    monkeypatch.setattr(installer, "projects_yaml_path", lambda: root / "projects.yaml")
    monkeypatch.setattr(config, "load_config", lambda *a, **k: None)
    monkeypatch.setattr(guarded_anchors, "resolve_active_plugins", lambda **k: None)
    monkeypatch.setattr(related_acquisition, "_related_config_source_anchors_report", lambda *a, **k: source)

    callers = [caller, harness] if caller == product else [caller, harness, product]
    assert guarded_anchors.refresh(callers, registry_root=root)["published"] == len(callers)
    reader = _load("guarded_anchor_map")
    guard = _load("cross_repo_guard")
    for checkout, delegated in [(caller, ["other"]), (harness, ["other", "product", "product-alias"])]:
        view = reader.read_map(checkout, root)
        assert view.status == "ready", view.reason
        assert not view.posture_errors
        assert [row["name"] for row in view.roots] == delegated
    if posture == "worktree":
        assert any(row["name"] == "product" and row["posture"] == "worktree"
                   for row in reader.read_map(caller, root).postures)

    def decide(
        checkout: Path, tool: str, args: dict[str, str], *, elevated: bool = False,
    ) -> dict[str, str] | None:
        return cast("dict[str, str] | None", guard.decide(
            {"toolName": tool, "cwd": str(checkout), "toolArgs": args},
            env={}, home=tmp_path, caller_elevated=elevated,
        ))

    local_edit = {"path": "new.txt"}
    if posture in {"base", "worktree"}:
        assert decide(caller, "edit", local_edit) is None
        assert decide(caller, "powershell", {"command": "git commit -m update"}) is None
    if reason:
        blocked = decide(caller, "edit", {"path": str(product / "new.txt")})
        assert blocked is not None and blocked["permissionDecision"] == "deny"
        assert reason in blocked["permissionDecisionReason"]
    if posture == "worktree":
        anchor_edit = decide(product, "edit", local_edit)
        assert anchor_edit is not None and anchor_edit["permissionDecision"] == "deny"
        assert reason in anchor_edit["permissionDecisionReason"]
    if posture == "elevated":
        assert decide(caller, "edit", local_edit, elevated=True) is None

    unrelated_edit = decide(caller, "edit", {"path": str(other / "new.txt")})
    assert unrelated_edit is not None and unrelated_edit["permissionDecision"] == "deny"
    assert "'other' is an agent-guarded repo" in unrelated_edit["permissionDecisionReason"]
    foreign_edit = decide(harness, "edit", {"path": str(caller / "new.txt")})
    assert foreign_edit is not None and foreign_edit["permissionDecision"] == "deny"
    assert "'product' is an agent-guarded repo" in foreign_edit["permissionDecisionReason"]


def test_preparation_does_not_recompute_other_prepared_callers(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    p.module.refresh(p.callers, registry_root=p.root)
    other_path = p.reader.map_path(p.callers[1], p.root)
    other = other_path.read_bytes()
    p.configurations.clear()
    p.related["first"].clear()
    assert p.module.prepare(p.callers[0]) == ""
    assert p.configurations == ["first"]
    assert p.reader.read_map(p.callers[0], p.root).roots == []
    assert other_path.read_bytes() == other


def test_registered_alias_and_physical_shell_targets_remain_guarded(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    from agent_worktrees import repos

    p = producer
    alias = p.target.parent / "registered-alias"
    if os.name == "nt":
        powershell = shutil.which("powershell.exe")
        if powershell is None:
            pytest.skip("native junction creator unavailable")
        completed = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command",
             "New-Item -ItemType Junction -Path $env:GUARD_LINK -Target $env:GUARD_TARGET -ErrorAction Stop | Out-Null"],
            env={**os.environ, "GUARD_LINK": str(alias), "GUARD_TARGET": str(p.target)},
            capture_output=True, text=True, timeout=15, creationflags=0x08000000,
        )
        assert completed.returncode == 0, completed.stderr
    else:
        alias.symlink_to(p.target, target_is_directory=True)
    original_root = repos.registered_entry_root
    p.registry.repos["target"].paths[repos._current_platform()] = str(alias)
    monkeypatch.setattr(repos, "registered_entry_root", lambda entry: (
        p.registered_entry_root(entry) if entry.name == "target" else original_root(entry)
    ))
    p.module.refresh(p.callers, registry_root=p.root)
    rows = p.reader.read_map(p.callers[0], p.root).roots
    assert rows[0]["path"] == p.reader.canonical(p.target)
    assert rows[0]["registered_path"] == os.path.abspath(alias)
    assert rows[0]["identity"]["root"] == p.reader.canonical(p.target)
    guard = _load("cross_repo_guard")
    for root in (alias, p.target):
        for command in (
            f"Set-Content -Path '{root / 'new.txt'}' -Value new",
            f"echo new > '{root / 'new.txt'}'",
            f"git -C '{root}' commit -m new",
        ):
            hit = guard.evaluate("powershell", {"command": command}, str(p.callers[0]), rows)
            assert hit is not None and hit["name"] == "target", command
        assert guard.evaluate(
            "powershell", {"command": f"Get-Content '{root / 'existing.txt'}'"},
            str(p.callers[0]), rows,
        ) is None


def test_failed_producer_withdraws_old_view_and_reports_failure(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    p = producer
    p.module.refresh(p.callers, registry_root=p.root)

    def failed(*args: Any) -> NoReturn:
        raise ValueError("synthetic acquisition failure")

    monkeypatch.setattr(p.module, "build_snapshot", failed)
    with pytest.raises(p.module.GuardPublicationError, match="views withdrawn"):
        p.module.refresh(registry_root=p.root)
    assert all(p.reader.read_map(caller, p.root).status == "unusable" for caller in p.callers)


@pytest.mark.parametrize("disabled", [False, True])
def test_resident_cross_repo_policy_skips_git_for_irrelevant_or_disabled_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disabled: bool) -> None:
    from agent_worktrees.__main__ import _ResidentHookPolicy

    guard = _load("cross_repo_guard")
    policy = _ResidentHookPolicy(None, ttl=30)
    monkeypatch.setattr(policy, "_module", lambda name: guard if name == "cross_repo_guard.py" else None)
    monkeypatch.setattr(guard._guard_map, "repository_identity", lambda *args: pytest.fail("unrelated Git traversal"))
    if disabled:
        monkeypatch.setenv("CROSS_REPO_GUARD", "off")
    else:
        monkeypatch.delenv("CROSS_REPO_GUARD", raising=False)
        monkeypatch.delenv("CROSS_REPO_GUARD_MODE", raising=False)
    command = "Set-Content new.txt -Value new" if disabled else "Get-Content existing.txt"
    assert policy.pre({
        "toolName": "powershell", "toolArgs": {"command": command}, "cwd": str(tmp_path),
    }) == {}


def test_binding_load_failure_is_observed_despite_an_outer_warm_config_cache(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import config, config_acquisition
    from agent_worktrees.config_cache import ConfigCacheSession, memoize_in_scope

    p = producer
    binding = p.root.parent / "binding.yaml"
    binding.write_text("knowledge_repo: knowledge\n")
    original = config.load_config

    def compute(*args: Any, **kwargs: Any) -> config.Config:
        config_acquisition.full_load_started()
        config._load_yaml_safe(binding)
        return original(*args, **kwargs)

    monkeypatch.setattr(config, "load_config", lambda *args, **kwargs: (
        memoize_in_scope(compute, *args, **kwargs)
    ))
    with ConfigCacheSession(ttl=None).scope():
        config.load_config(
            p.root / "first" / "config.yaml", project="first",
            include_control_plane_related_pr=False, include_knowledge_preferences=False,
        )
        p.module.refresh(p.callers, registry_root=p.root)
        binding.write_text("knowledge_repo: [\n")
        with pytest.raises(p.module.GuardPublicationError, match="configuration acquisition unavailable"):
            p.module.refresh(registry_root=p.root)
        assert all(p.reader.read_map(caller, p.root).status == "unusable" for caller in p.callers)
        binding.write_text("knowledge_repo: knowledge\n")
        assert p.module.refresh(registry_root=p.root)["published"] == 2


def test_activation_acquisition_uses_the_configuration_agent_home(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    p = producer
    home = p.root.parent / "selected-home"
    monkeypatch.setenv("AGENT_HOME", str(home))
    selected = []

    def activation(**kwargs: Any) -> dict[str, Path]:
        selected.append(kwargs["home"])
        return kwargs

    monkeypatch.setattr(p.module, "resolve_active_plugins", activation)
    assert p.module.refresh(p.callers, registry_root=p.root)["published"] == 2
    assert selected == [home, home]


@pytest.mark.parametrize("state", ["absent", "appeared", "unreadable"])
def test_optional_presence_observation_is_qualified_before_publication(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    from agent_worktrees import config, config_acquisition

    p = producer
    source = p.root.parent / "optional.yaml"
    original = config.load_config
    original_exists = Path.exists
    original_stat = os.stat
    if state == "unreadable":
        monkeypatch.setattr(Path, "exists", lambda path, *args, **kwargs: (
            False if path == source else original_exists(path, *args, **kwargs)
        ))

        def unreadable(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
            if isinstance(path, (str, Path)) and Path(path) == source:
                raise PermissionError("synthetic inaccessible optional source")
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", unreadable)

    def load(*args: Any, **kwargs: Any) -> config.Config:
        present = config_acquisition.source_exists(source, "optional-source")
        if state == "appeared" and not present:
            source.write_text("value: changed\n")
        return original(*args, **kwargs)

    monkeypatch.setattr(config, "load_config", load)
    if state == "absent":
        assert p.module.refresh(p.callers, registry_root=p.root)["published"] == 2
    else:
        with pytest.raises(p.module.GuardPublicationError, match="configuration acquisition unavailable"):
            p.module.refresh(p.callers, registry_root=p.root)
        assert p.reader.read_map(p.callers[0], p.root).status == "unusable"


@pytest.mark.parametrize("state", ["absent", "empty", "invalid", "unreadable"])
def test_inrepo_completion_keeps_optional_absence_publishable(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    from agent_worktrees import config, git_ops

    p = producer
    if state in ("invalid", "unreadable"):
        p.module.refresh(p.callers, registry_root=p.root)
    paths = [config.inrepo_config_path(caller) for caller in p.callers]
    if state != "absent":
        for path in paths:
            path.parent.mkdir(parents=True)
            path.write_text({
                "empty": "", "invalid": "marker: [\n", "unreadable": "marker: value\n",
            }[state])
    original = config.load_config
    original_open = open
    values = []

    def offline(*args: Any, **kwargs: Any) -> SimpleNamespace:
        assert args == ("symbolic-ref", "-q", "refs/remotes/origin/HEAD")
        return SimpleNamespace(returncode=1, stdout="")

    def unreadable(file: str | os.PathLike[str] | int, *args: Any, **kwargs: Any) -> IO[Any]:
        if isinstance(file, (str, os.PathLike)) and Path(file) in paths:
            raise PermissionError("synthetic unreadable in-repository configuration")
        return cast(IO[Any], original_open(file, *args, **kwargs))

    def load(*args: Any, **kwargs: Any) -> config.Config:
        anchor = p.callers[("first", "second").index(kwargs["project"])]
        values.append(config._load_inrepo_config(str(anchor)))
        return original(*args, **kwargs)

    monkeypatch.setattr(git_ops, "git", offline)
    monkeypatch.setattr(getattr(config, "registry_paths"), "installation_context", lambda: None)
    monkeypatch.setattr(config, "load_config", load)
    if state == "unreadable":
        monkeypatch.setattr("builtins.open", unreadable)
    if state in ("absent", "empty"):
        assert p.module.refresh(p.callers, registry_root=p.root)["published"] == 2
        assert values == [{}, {}]
        assert p.reader.read_map(p.callers[0], p.root).roots[0]["name"] == "target"
        assert p.reader.read_map(p.callers[1], p.root).roots == []
    else:
        with pytest.raises(p.module.GuardPublicationError, match="configuration acquisition unavailable"):
            p.module.refresh(p.callers, registry_root=p.root)
        assert all(p.reader.read_map(caller, p.root).status == "unusable" for caller in p.callers)


@pytest.mark.parametrize("machine_source", ["unset", "global", "project", "registry-failure"])
def test_execution_completion_preserves_guard_publication_findings(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, machine_source: str) -> None:
    from agent_worktrees import config, config_acquisition, state_root

    p = producer
    original = config.load_config
    machine = "fixture"
    monkeypatch.setattr(config, "detect_platform", lambda: "windows")
    monkeypatch.setattr(state_root, "config_source_anchors", lambda cfg, **kwargs: [
        SimpleNamespace(anchor=cfg.default_repo.anchor),
    ])

    def registry(*args: Any, **kwargs: Any) -> NoReturn:
        raise FileNotFoundError("synthetic execution registry failure")

    if machine_source == "registry-failure":
        p.module.refresh(p.callers, registry_root=p.root)
        for caller in p.callers:
            (caller / "machines.yaml").write_text("machines: {}\n")
        monkeypatch.setattr(config, "load_machines_yaml", registry)

    def load(*args: Any, **kwargs: Any) -> config.Config:
        project = kwargs["project"]
        caller = p.callers[("first", "second").index(project)]
        selected = config.Config(
            srcroot=str(caller.parent), machine=machine, platform="windows", repo_name=project,
            repos={project: config.RepoConfig(anchor=str(caller), worktree_root=str(caller.parent / "trees"))},
        )
        configured = machine_source != "unset"
        result = cast(Callable[[config.Config, str, dict[str, str], dict[str, str]], config.Config], config_acquisition.execution_config)(
            selected, machine if configured else "",
            {"machine": machine} if machine_source == "project" else {},
            {"machine": machine} if machine_source in ("global", "registry-failure") else {},
        )
        assert result.machine == machine
        return original(*args, **kwargs)

    monkeypatch.setattr(config, "load_config", load)
    if machine_source == "registry-failure":
        with pytest.raises(p.module.GuardPublicationError, match="execution-registry-failed"):
            p.module.refresh(registry_root=p.root)
        assert all(p.reader.read_map(caller, p.root).status == "unusable" for caller in p.callers)
    else:
        assert p.module.refresh(p.callers, registry_root=p.root)["published"] == 2
        assert p.reader.read_map(p.callers[0], p.root).roots[0]["name"] == "target"
        assert p.reader.read_map(p.callers[1], p.root).roots == []


def test_unreadable_declared_guarded_checkout_is_not_complete_empty(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import repos

    p = producer
    p.module.refresh(p.callers, registry_root=p.root)
    original_root = repos.registered_entry_root
    original_local = repos.RepoEntry.local_path
    monkeypatch.setattr(repos.RepoEntry, "local_path", lambda entry: (
        str(p.target) if entry.name == "target" else original_local(entry)
    ))

    def unavailable(entry: repos.RepoEntry) -> Path:
        if entry.name == "target":
            raise RepositoryResolutionError("synthetic unreadable checkout") from PermissionError()
        return original_root(entry)

    monkeypatch.setattr(repos, "registered_entry_root", unavailable)
    with pytest.raises(p.module.GuardPublicationError, match="guarded checkout .* unavailable"):
        p.module.refresh(registry_root=p.root)
    assert p.reader.read_map(p.callers[0], p.root).status == "unusable"
    assert p.reader.read_map(p.callers[1], p.root).status == "ready"
    assert p.reader.read_map(p.callers[1], p.root).posture_errors == ["target"]
    monkeypatch.setattr(repos, "registered_entry_root", original_root)
    assert p.module.refresh(registry_root=p.root)["published"] == 2
    assert p.reader.read_map(p.callers[0], p.root).roots[0]["name"] == "target"


def test_project_posture_changes_refresh_prepared_facts(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import installer

    p = producer
    p.registry.repos["first"].repo_class = "worktree"
    p.registry.repos["second"].repo_class = "singleton"
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    monkeypatch.setattr(installer, "projects_yaml_path", lambda: p.root / "projects.yaml")
    p.module.refresh(p.callers, registry_root=p.root)
    before = p.reader.read_map(p.callers[0], p.root)
    assert any(row["name"] == "first" for row in before.postures)
    installer.write_projects_registry({
        "projects": {"first": {"base_repo": True}, "second": {"elevated": True}},
    })
    after = p.reader.read_map(p.callers[0], p.root)
    assert not any(row["name"] == "first" for row in after.postures)
    assert next(row for row in after.postures if row["name"] == "second")["elevated"]


def test_supplemental_subdirectory_does_not_poison_confirmed_roots(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import repos

    p = producer
    nested = p.callers[1] / "subdirectory"
    nested.mkdir()
    p.registry.repos["second"].repo_class = "reference"
    original = repos.registered_entry_root
    monkeypatch.setattr(repos, "registered_entry_root", lambda entry: (
        nested if entry.name == "second" else original(entry)
    ))
    p.module.refresh(p.callers, registry_root=p.root)
    result = p.reader.read_map(p.callers[0], p.root)
    assert result.status == "ready" and result.roots[0]["name"] == "target"
    assert result.posture_errors == ["second"]
    assert not any(row["name"] == "second" for row in result.postures)


def test_failed_projects_read_keeps_only_confirmed_delegated_roots(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import installer

    p = producer
    p.registry.repos["first"].repo_class = "worktree"
    p.registry.repos["second"].repo_class = "singleton"

    def unavailable(*, strict: bool=False) -> NoReturn:
        assert strict
        raise PermissionError("synthetic unreadable project registry")

    monkeypatch.setattr(installer, "read_projects_registry", unavailable)
    p.module.refresh(p.callers, registry_root=p.root)
    result = p.reader.read_map(p.callers[0], p.root)
    assert result.status == "ready" and result.roots[0]["name"] == "target"
    assert result.postures == []
    assert result.posture_errors == sorted(p.registry.repos)


@pytest.mark.parametrize("consumer", ["hook", "withdraw", "refresh"])
def test_nonregular_map_is_rejected_by_every_reader(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, consumer: str) -> None:
    p = producer
    p.module.refresh(p.callers, registry_root=p.root)
    path = p.reader.map_path(p.callers[0], p.root)
    original_lstat = Path.lstat

    def nonregular(selected: Path, *args: Any, **kwargs: Any) -> os.stat_result | SimpleNamespace:
        if selected == path:
            return SimpleNamespace(st_mode=stat.S_IFIFO, st_file_attributes=0)
        return original_lstat(selected, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", nonregular)
    monkeypatch.setattr(p.module, "_reader", lambda: p.reader)
    if consumer == "hook":
        assert p.reader.read_map(p.callers[0], p.root).status == "unusable"
    elif consumer == "withdraw":
        p.module._withdraw_views(path.parent, paths=[path])
        data = json.loads(path.read_text())
        assert data["inventory_authority"] == "unavailable"
        assert "source_root" not in data
    else:
        assert p.module.refresh(registry_root=p.root)["published"] == 1


def test_missing_reader_refuses_source_mutation_without_destroying_retry_scopes(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    p.module.refresh(p.callers)
    paths = [p.reader.map_path(caller, p.root) for caller in p.callers]
    before = [path.read_bytes() for path in paths]
    effects = []

    def missing() -> NoReturn:
        raise p.module.GuardPublicationError("guard-map reader is unavailable")

    monkeypatch.setattr(p.module, "_reader", missing)
    with pytest.raises(p.module.GuardPublicationError, match="reader is unavailable"):
        p.module.managed_write(lambda: effects.append("source written"))
    assert effects == []
    assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize("operation", ["refresh", "managed_write"])
def test_failed_map_listing_cannot_mutate_sources_or_report_empty_success(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *args: p.root)
    p.module.refresh(p.callers)
    directory = p.root / "guarded-anchors"
    paths = [p.reader.map_path(caller, p.root) for caller in p.callers]
    before = [path.read_bytes() for path in paths]
    original = os.scandir
    effects = []

    def unavailable(path: Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        if isinstance(path, (str, Path)) and Path(path) == directory:
            raise PermissionError("synthetic unreadable map inventory")
        return original(path)

    monkeypatch.setattr(p.module.os, "scandir", unavailable)
    with pytest.raises(PermissionError, match="unreadable map inventory"):
        if operation == "refresh":
            p.module.refresh()
        else:
            p.module.managed_write(lambda: effects.append("source written"))
    assert effects == []
    assert [path.read_bytes() for path in paths] == before


def test_indirected_map_store_cannot_read_or_mutate_another_store(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    directory = p.root / "guarded-anchors"
    directory.parent.mkdir(parents=True)
    foreign = p.root.parent / "foreign" / "guarded-anchors"
    foreign.mkdir(parents=True)
    path = foreign / p.reader.map_path(p.callers[0], p.root).name
    path.write_text(json.dumps(_snapshot(p.reader, p.callers[0], p.root)))
    before = path.read_bytes()
    if os.name == "nt":
        powershell = shutil.which("powershell.exe")
        if powershell is None:
            pytest.skip("native junction creator unavailable")
        completed = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command",
             "New-Item -ItemType Junction -Path $env:GUARD_LINK -Target $env:GUARD_TARGET -ErrorAction Stop | Out-Null"],
            env={**os.environ, "GUARD_LINK": str(directory), "GUARD_TARGET": str(foreign)},
            capture_output=True, text=True, timeout=15, creationflags=0x08000000,
        )
        assert completed.returncode == 0, completed.stderr
    else:
        directory.symlink_to(foreign, target_is_directory=True)
    assert p.reader.read_map(p.callers[0], p.root).status == "unusable"
    with pytest.raises(ValueError, match="indirected"):
        p.module.refresh()
    effects = []
    with pytest.raises(ValueError, match="indirected"):
        p.module.managed_write(lambda: effects.append("source written"))
    assert effects == []
    assert path.read_bytes() == before
    assert list(foreign.iterdir()) == [path]


@pytest.mark.parametrize("operation,failed_read", [
    ("refresh", 1), ("refresh", 2),
    ("prepare", 1), ("prepare", 2),
    ("managed_write", 1), ("managed_write", 2), ("managed_write", 3),
])
def test_transient_map_read_failure_preserves_retry_scope(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, operation: str, failed_read: int) -> None:
    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *args: p.root)
    p.module.refresh(p.callers)
    path = p.reader.map_path(p.callers[0], p.root)
    original = p.module._view_data
    reads = 0
    effects = []

    def unavailable(selected: Path, reader: ModuleType) -> Any:
        nonlocal reads
        if selected == path:
            reads += 1
            if reads == failed_read:
                raise PermissionError("synthetic transient map read failure")
        return original(selected, reader)

    monkeypatch.setattr(p.module, "_view_data", unavailable)
    if operation == "prepare":
        assert "transient map read failure" in p.module.prepare(p.callers[0])
    else:
        with pytest.raises((PermissionError, p.module.GuardPublicationError), match="transient map read failure"):
            if operation == "refresh":
                p.module.refresh()
            else:
                p.module.managed_write(lambda: effects.append("source written"))
    assert reads == failed_read
    assert effects == (["source written"] if operation == "managed_write" and failed_read > 1 else [])
    for caller, project in zip(p.callers, ("first", "second")):
        data = json.loads(p.reader.map_path(caller, p.root).read_bytes())
        assert data["source_root"] == p.reader.canonical(caller)
        assert data["source_project"] == project
    if effects:
        assert all(p.reader.read_map(caller, p.root).status == "unusable" for caller in p.callers)
    monkeypatch.setattr(p.module, "_view_data", original)
    assert p.module.refresh()["published"] == 2
    assert p.reader.read_map(p.callers[0], p.root).roots[0]["name"] == "target"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="native FIFO unavailable")
def test_native_fifo_does_not_block_hook_withdrawal_or_prepared_scan(producer: SimpleNamespace) -> None:
    p = producer
    p.module.refresh(p.callers, registry_root=p.root)
    path = p.reader.map_path(p.callers[0], p.root)

    def fifo() -> None:
        path.unlink(missing_ok=True)
        getattr(os, "mkfifo")(path)

    fifo()
    assert p.reader.read_map(p.callers[0], p.root).status == "unusable"
    p.module._withdraw_views(path.parent, paths=[path])
    assert json.loads(path.read_text())["inventory_authority"] == "unavailable"
    fifo()
    assert p.module.refresh(registry_root=p.root)["published"] == 1
    assert stat.S_ISREG(path.lstat().st_mode)


def test_interrupted_refresh_retains_all_prepared_caller_retry_scopes(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    p = producer
    p.module.refresh(p.callers, registry_root=p.root)
    original_write = p.module._atomic_write

    def interrupt_publication(path: Path, content: str) -> None:
        if json.loads(content).get("inventory_authority") == "complete":
            raise KeyboardInterrupt("synthetic interrupted acquisition")
        original_write(path, content)

    monkeypatch.setattr(p.module, "_atomic_write", interrupt_publication)
    with pytest.raises(KeyboardInterrupt):
        p.module.refresh(registry_root=p.root)
    assert all(p.reader.map_path(caller, p.root).is_file() for caller in p.callers)
    assert [
        json.loads(p.reader.map_path(caller, p.root).read_text())["source_project"]
        for caller in p.callers
    ] == ["first", "second"]
    monkeypatch.setattr(p.module, "_atomic_write", original_write)
    assert p.module.refresh(registry_root=p.root)["published"] == 2
    assert all(p.reader.read_map(caller, p.root).status == "ready" for caller in p.callers)


def test_transient_checkout_identity_failure_retains_scope_for_later_refresh(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    p = producer
    p.module.refresh(p.callers, registry_root=p.root)
    monkeypatch.setattr(p.module, "_reader", lambda: p.reader)
    original = p.reader.repository_identity
    selected = p.reader.canonical(p.callers[0])
    monkeypatch.setattr(p.reader, "repository_identity", lambda path: (
        None if p.reader.canonical(path) == selected else original(path)
    ))
    with pytest.raises(p.module.GuardPublicationError, match="checkout identity is unavailable"):
        p.module.refresh(registry_root=p.root)
    assert p.reader.map_path(p.callers[0], p.root).is_file()
    monkeypatch.setattr(p.reader, "repository_identity", original)
    assert p.module.refresh(registry_root=p.root)["published"] == 2
    assert p.reader.read_map(p.callers[0], p.root).status == "ready"


def test_unavailable_registered_identity_is_not_a_removed_caller(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import repos

    p = producer
    p.module.refresh(p.callers, registry_root=p.root)
    original_root = repos.registered_entry_root
    original_local = repos.RepoEntry.local_path
    monkeypatch.setattr(repos.RepoEntry, "local_path", lambda entry: (
        str(p.callers[0]) if entry.name == "first" else original_local(entry)
    ))

    def unavailable(entry: repos.RepoEntry) -> Path:
        if entry.name == "first":
            raise RepositoryResolutionError("synthetic unavailable registered path")
        return original_root(entry)

    monkeypatch.setattr(repos, "registered_entry_root", unavailable)
    with pytest.raises(p.module.GuardPublicationError, match="registration identity is unavailable"):
        p.module.refresh(registry_root=p.root)
    assert p.reader.map_path(p.callers[0], p.root).is_file()
    monkeypatch.setattr(repos, "registered_entry_root", original_root)
    assert p.module.refresh(registry_root=p.root)["published"] == 2


@pytest.mark.parametrize("operation", ["refresh", "managed_write"])
def test_publication_lock_order_allows_registry_owned_nested_work(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    import threading

    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    original_lock = p.module.registry_lock
    requested = threading.Event()
    effects = []

    @contextmanager
    def observe_registry_lock(path: Path) -> Iterator[None]:
        requested.set()
        with original_lock(path):
            yield

    monkeypatch.setattr(p.module, "registry_lock", observe_registry_lock)
    with ThreadPoolExecutor(max_workers=1) as workers:
        with original_lock(p.root / "repos.yaml"):
            call = p.module.refresh if operation == "refresh" else (
                lambda: p.module.managed_write(lambda: effects.append("parallel"))
            )
            future = workers.submit(call)
            assert requested.wait(timeout=5)
            p.module.managed_write(lambda: effects.append("nested"))
            assert effects == ["nested"]
        future.result(timeout=5)
    assert effects == (["nested"] if operation == "refresh" else ["nested", "parallel"])


def test_removed_registered_caller_is_retired_but_explicit_request_errors(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    p.module.refresh(p.callers)
    p.module.managed_write(lambda: p.registry.repos.pop("first"))
    assert p.reader.read_map(p.callers[0], p.root).status == "missing"
    assert p.reader.read_map(p.callers[1], p.root).status == "ready"
    assert p.module.refresh()["published"] == 1
    with pytest.raises(p.module.GuardPublicationError, match="no available selected-registry registration"):
        p.module.refresh([p.callers[0]])
    assert p.reader.read_map(p.callers[0], p.root).status == "unusable"
    assert p.module.refresh()["published"] == 1
    assert p.reader.read_map(p.callers[0], p.root).status == "missing"


def test_removed_caller_retires_even_when_unrelated_registration_is_unavailable(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import repos

    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    p.module.refresh(p.callers)
    original_root = repos.registered_entry_root
    original_local = repos.RepoEntry.local_path
    monkeypatch.setattr(repos.RepoEntry, "local_path", lambda entry: (
        str(p.target) if entry.name == "target" else original_local(entry)
    ))

    def unavailable(entry: repos.RepoEntry) -> Path:
        if entry.name == "target":
            raise RepositoryResolutionError("synthetic unrelated unavailable path")
        return original_root(entry)

    monkeypatch.setattr(repos, "registered_entry_root", unavailable)
    p.module.managed_write(lambda: p.registry.repos.pop("first"))
    assert p.reader.read_map(p.callers[0], p.root).status == "missing"
    assert p.reader.read_map(p.callers[1], p.root).status == "ready"
    assert p.module.refresh()["published"] == 1


def test_initial_resident_preparation_refreshes_views_and_reports_unavailability(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    p.module.refresh(p.callers)
    p.related["first"].clear()
    p.module.prepare_resident()
    assert p.reader.read_map(p.callers[0], p.root).roots == []
    assert capsys.readouterr().err == ""

    def failed(*args: Any) -> NoReturn:
        raise p.module.GuardPublicationError("synthetic acquisition unavailable")

    monkeypatch.setattr(p.module, "build_snapshot", failed)
    p.module.prepare_resident()
    assert "initial preparation failed (fail-open)" in capsys.readouterr().err
    assert all(p.reader.read_map(caller, p.root).status == "unusable" for caller in p.callers)


def test_resident_preparation_runs_in_background_without_blocking_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from agent_worktrees import guarded_anchors

    release = threading.Event()
    finished = threading.Event()

    def slow_refresh(*_a: Any, **_k: Any) -> dict[str, Any]:
        assert release.wait(10)
        finished.set()
        return {"published": 0, "generation": "g"}

    monkeypatch.setattr(guarded_anchors, "refresh", slow_refresh)
    thread = guarded_anchors.start_resident_preparation()
    assert thread.daemon and thread.is_alive() and not finished.is_set()
    release.set()
    thread.join(10)
    assert finished.is_set() and not thread.is_alive()


def test_settle_resident_preparation_waits_bounded_and_reports_unfinished(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import threading

    from agent_worktrees import guarded_anchors

    release = threading.Event()

    def slow_refresh(*_a: Any, **_k: Any) -> dict[str, Any]:
        assert release.wait(10)
        return {"published": 0, "generation": "g"}

    monkeypatch.setattr(guarded_anchors, "refresh", slow_refresh)
    thread = guarded_anchors.start_resident_preparation()
    assert guarded_anchors.settle_resident_preparation(thread, timeout=0.05) is False
    assert "unfinished at retirement" in capsys.readouterr().err
    release.set()
    assert guarded_anchors.settle_resident_preparation(thread, timeout=10) is True
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("refuse", [False, True])
def test_managed_validation_precedes_withdrawal_and_preserves_views_on_refusal(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, refuse: bool) -> None:
    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    p.module.refresh(p.callers, registry_root=p.root)
    before = {p.reader.map_path(caller, p.root): p.reader.map_path(caller, p.root).read_bytes() for caller in p.callers}
    calls = []

    def validate() -> None:
        calls.append("validate")
        assert all(p.reader.read_map(caller, p.root).status == "ready" for caller in p.callers)
        if refuse:
            raise ValueError("synthetic validation refusal")

    def write() -> None:
        calls.append("write")
        assert all(p.reader.read_map(caller, p.root).status == "unusable" for caller in p.callers)

    if refuse:
        with pytest.raises(ValueError, match="validation refusal"):
            p.module.managed_write(write, validate=validate)
        assert calls == ["validate"]
        assert all(path.read_bytes() == content for path, content in before.items())
    else:
        p.module.managed_write(write, validate=validate)
        assert calls == ["validate", "write"]
    assert all(p.reader.read_map(caller, p.root).status == "ready" for caller in p.callers)


@pytest.mark.parametrize("budgeted", [False, True])
def test_managed_write_withdraws_before_mutation_and_retains_failed_scope(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, budgeted: bool) -> None:
    from agent_procutil.owned_budget import OwnedExecutionBudget

    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    p.module.refresh(p.callers, registry_root=p.root)
    directory = p.root / "guarded-anchors"
    before_files = set(directory.iterdir())
    arguments = {"budget": OwnedExecutionBudget.from_timeout(5, cleanup_reserve=1)} if budgeted else {}

    def failed_write() -> NoReturn:
        assert all(p.reader.read_map(caller, p.root).status == "unusable" for caller in p.callers)
        raise ValueError("synthetic partially completed mutation")

    with pytest.raises(ValueError, match="partially completed"):
        p.module.managed_write(failed_write, **arguments)
    assert all(p.reader.read_map(caller, p.root).status == "unusable" for caller in p.callers)
    assert set(directory.iterdir()) == before_files
    assert p.module.refresh(registry_root=p.root)["published"] == 2


def test_failed_prewrite_restoration_retains_previous_views_and_requires_owner_recovery(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_procutil.owned_budget import OwnedExecutionBudget

    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    p.module.refresh(p.callers, registry_root=p.root)
    directory = p.root / "guarded-anchors"
    before_files = set(directory.iterdir())
    previous = {p.reader.map_path(caller, p.root).read_bytes() for caller in p.callers}
    original = p.module._withdraw_views

    def expired(*args: Any, **kwargs: Any) -> NoReturn:
        original(*args, **kwargs)
        raise TimeoutError("synthetic prewrite execution expiry")

    def failed_restore(*args: Any) -> NoReturn:
        raise PermissionError("synthetic restoration failure")

    with monkeypatch.context() as fault:
        fault.setattr(p.module, "_withdraw_views", expired)
        fault.setattr(p.module, "_restore_withdrawn", failed_restore)
        with pytest.raises(p.module.GuardPublicationError, match="restoration incomplete"):
            p.module.managed_write(
                lambda: pytest.fail("An aborted withdrawal must not start source mutation."),
                budget=OwnedExecutionBudget.from_timeout(5, cleanup_reserve=1),
            )
    assert all(p.reader.read_map(caller, p.root).status == "unusable" for caller in p.callers)
    retained = set(directory.iterdir()) - before_files
    assert len(retained) == len(p.callers)
    assert {path.read_bytes() for path in retained} == previous
    assert p.module.refresh(registry_root=p.root)["published"] == 2
    assert all(p.reader.read_map(caller, p.root).status == "ready" for caller in p.callers)


def test_managed_write_reports_completed_source_before_publication_failure(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    p.module.refresh(p.callers, registry_root=p.root)
    effects = []

    def failed_publication(*args: Any, **kwargs: Any) -> NoReturn:
        raise p.module.GuardPublicationError("synthetic publisher failure")

    monkeypatch.setattr(p.module, "_refresh_locked", failed_publication)
    with pytest.raises(p.module.GuardPublicationError, match="source write completed"):
        p.module.managed_write(lambda: effects.append("source written"))
    assert effects == ["source written"]
    assert all(p.reader.read_map(caller, p.root).status == "unusable" for caller in p.callers)


def test_indeterminate_acquisition_is_not_a_complete_empty_map(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from dropin_registry import ScanAuthority
    from agent_worktrees import related_acquisition
    from agent_worktrees.acquisition_report import AcquisitionReport, SourceObservation
    from agent_worktrees.related import RelatedConfig

    p = producer
    monkeypatch.setattr(related_acquisition, "read_related_grafted_report", lambda *a: AcquisitionReport(
        "related", RelatedConfig(), (
            SourceObservation("synthetic", "related-file", ScanAuthority.INDETERMINATE),
        ),
    ))
    with pytest.raises(p.module.GuardPublicationError):
        p.module.refresh(p.callers, registry_root=p.root)
    assert p.reader.read_map(p.callers[0], p.root).status == "unusable"


def test_managed_related_mutations_publish_after_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import guarded_anchors as producer, registry_paths, related, repos

    caller = _repo(tmp_path / "caller")
    registry = tmp_path / "registry"
    monkeypatch.setattr(registry_paths, "registry_root", lambda *a: registry)
    observed: list[tuple[related.RelatedConfig, list[str]]] = []
    monkeypatch.setattr(producer, "_refresh_locked", lambda root, callers, **kwargs: observed.append(
        (related.read_related(caller), callers),
    ))
    related.write_related(caller, related.RelatedConfig(
        related={"target": related.RelatedEntry(name="target", delegate="agent-bridge")},
    ))
    related.set_primary(caller, "target")
    assert related.remove_related(caller, "target")
    assert list(observed[0][0].related) == ["target"]
    assert observed[1][0].primary == "target"
    assert not observed[2][0].related
    assert all(row[1] == [_load("guarded_anchor_map").canonical(caller)] for row in observed)
    monkeypatch.setattr(repos, "_repos_yaml_path", lambda: registry / "repos.yaml")
    repos.write_registry(repos.ReposRegistry())
    assert observed[-1][1] == []


def test_plugin_related_mutation_refreshes_views_without_preparing_plugin_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import guarded_anchors as producer, registry_paths, related

    caller = _repo(tmp_path / "caller")
    plugin = caller / ".ai" / "sample"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text('{"name":"sample"}')
    monkeypatch.setattr(registry_paths, "registry_root", lambda *a: tmp_path / "registry")
    observed: list[list[str]] = []
    monkeypatch.setattr(producer, "_refresh_locked", lambda root, callers, **kwargs: observed.append(callers))
    related.write_related(plugin, related.RelatedConfig())
    assert observed == [[]]


@pytest.mark.parametrize("unrelated_unavailable", [False, True])
def test_unregistered_related_write_refreshes_existing_callers_without_requiring_registration(
    producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], unrelated_unavailable: bool,
) -> None:
    from agent_worktrees import related, repos

    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    p.module.refresh(p.callers)
    caller = _repo(p.root.parent / "unregistered")
    if unrelated_unavailable:
        p.registry.repos["unrelated"] = repos.RepoEntry(name="unrelated")
        original_root = repos.registered_entry_root
        original_local = repos.RepoEntry.local_path
        monkeypatch.setattr(repos.RepoEntry, "local_path", lambda entry: (
            str(p.root.parent / "unavailable") if entry.name == "unrelated" else original_local(entry)
        ))

        def unavailable(entry: repos.RepoEntry) -> Path:
            if entry.name == "unrelated":
                raise RepositoryResolutionError("synthetic unrelated unavailable path")
            return original_root(entry)

        monkeypatch.setattr(repos, "registered_entry_root", unavailable)
    related.write_related(caller, related.RelatedConfig(primary="target"))
    assert related.read_related(caller).primary == "target"
    assert p.reader.read_map(caller, p.root).status == "missing"
    assert all(p.reader.read_map(path, p.root).status == "ready" for path in p.callers)
    if unrelated_unavailable:
        assert "new caller registration unavailable; not prepared" in capsys.readouterr().err


def test_explicit_refresh_command_and_strict_argument_rejection(producer: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    p = producer
    monkeypatch.setattr(p.module.registry_paths, "registry_root", lambda *a: p.root)
    assert p.module.main(["--repo", str(p.callers[0]), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["published"] == 1
    with pytest.raises(SystemExit) as exc:
        p.module.main(["--unknown"])
    assert exc.value.code == 2


def test_native_entry_cold_warm_missing_map_and_deployed_reader_closure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import installer

    reader = _load("guarded_anchor_map")
    caller = _repo(tmp_path / "caller")
    target = _repo(tmp_path / "target")
    home = tmp_path / "home"
    registry = home / ".agent-worktrees"
    path = reader.map_path(caller, registry)
    path.parent.mkdir(parents=True)
    scripts = tmp_path / "bin"
    scripts.mkdir()
    monkeypatch.setattr(installer, "bin_dir", lambda: scripts)
    monkeypatch.setattr(installer, "install_dir", lambda: tmp_path / "installation")
    assert installer.deploy_wrappers(Path(installer.__file__).resolve().parents[4])
    path.write_text(json.dumps(_snapshot(reader, caller, registry, [{
        "name": "target", "delegate": "agent-bridge", "path": str(target),
        "locus": None, "identity": reader.repository_identity(target),
    }])))
    environment = dict(os.environ, HOME=str(home), USERPROFILE=str(home), AGENT_HOME=str(home))
    for key in ("COPILOT_EXTENSIONS_CONTEXT", "CROSS_REPO_GUARD", "CROSS_REPO_GUARD_MODE"):
        environment.pop(key, None)
    payload = {"toolName": "edit", "cwd": str(caller), "toolArgs": {"path": str(target / "new")}}
    for exists, reader_available in ((True, True), (True, True), (False, True), (False, False)):
        if not exists:
            path.unlink(missing_ok=True)
        if not reader_available:
            (scripts / "guarded_anchor_map.py").unlink()
        completed = subprocess.run(
            [sys.executable, "-I", str(scripts / "cross_repo_guard.py")],
            input=json.dumps(payload), text=True, capture_output=True,
            cwd=caller, env=environment, timeout=10,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        assert completed.returncode == 0
        if exists:
            assert json.loads(completed.stdout)["permissionDecision"] == "deny"
        else:
            assert completed.stdout == "" and "fail-open" in completed.stderr
    assert not (target / "new").exists()


def test_concurrent_publication_exposes_only_whole_maps(producer: SimpleNamespace) -> None:
    from concurrent.futures import ThreadPoolExecutor

    p = producer
    p.module.refresh(p.callers, registry_root=p.root)
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [
            workers.submit(p.module.refresh, registry_root=p.root)
            for _ in range(2)
        ]
        for _ in range(20):
            for caller in p.callers:
                result = p.reader.read_map(caller, p.root)
                assert result.status in {"ready", "missing", "unusable"}
                if result.status == "ready" and caller == p.callers[0]:
                    assert len(result.roots) == 1
        assert all(future.result()["published"] == 2 for future in futures)


def test_producer_uses_real_caller_overlay_precedence_and_managed_removal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import yaml

    from dropin_registry import ScanAuthority
    from agent_worktrees import config, guarded_anchors, machine_config, registry_paths, related, repos, state_root
    from agent_worktrees.acquisition_report import AcquisitionReport, SourceObservation
    from agent_worktrees.repos_registry_transaction import revision

    reader = _load("guarded_anchor_map")
    root = tmp_path / "registry"
    home = tmp_path / "home"
    callers = {name: _repo(tmp_path / name) for name in ("first", "second")}
    targets = {name: _repo(tmp_path / name) for name in ("target", "knowledge-only", "plugin-only")}
    paths = {**callers, **targets}
    registry = repos.ReposRegistry(
        repos={
            name: repos.RepoEntry(name=name, paths={repos._current_platform(): str(path)})
            for name, path in paths.items()
        },
        _baseline=(str((root / "repos.yaml").resolve()), revision(None)),
    )
    knowledge = {name: tmp_path / f"knowledge-{name}" for name in callers}
    local = {name: root / name for name in callers}
    plugin = home / ".copilot" / "installed-plugins" / "fixture" / "sample"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text('{"name":"sample"}')

    def entry(delegate: str, location: str) -> dict[str, Any]:
        return {"delegate": {"via": delegate}, "locus": {"preferred": f"machine:{location}"}}

    def layer(anchor: Path, entries: dict[str, Any], *, direct: bool=False, plugin_owned: bool=False) -> None:
        directory = (
            Path() if direct else Path(related.INREPO_DIRNAME)
            if plugin_owned else related.CANONICAL_RELATED_DIR
        )
        path = anchor / directory / related.RELATED_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump({"related": entries}))

    layer(plugin, {
        "target": entry("agent-bridge", "plugin"),
        "plugin-only": entry("agent-bridge", "plugin"),
    }, plugin_owned=True)
    for name, caller in callers.items():
        layer(caller, {"target": entry("agent-codespaces", f"base-{name}")})
        layer(knowledge[name], {
            "target": entry("agent-containers", f"knowledge-{name}"),
            "knowledge-only": entry("agent-codespaces" if name == "first" else "none", "knowledge"),
        })
    layer(root, {"target": entry("agent-bridge", "global")}, direct=True)
    layer(local["first"], {"target": entry("agent-codespaces", "exact-first")})
    layer(local["second"], {})

    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv(related.INSTALLED_PLUGINS_ENV, raising=False)
    monkeypatch.setattr(registry_paths, "registry_root", lambda *args: root)
    monkeypatch.setattr(config, "install_dir", lambda: root)
    monkeypatch.setattr(config, "project_dir", lambda name: local[name])
    monkeypatch.setattr(guarded_anchors, "read_registry", lambda *args, **kwargs: registry)
    monkeypatch.setattr(repos, "registered_entry_root", lambda item: paths[item.name])

    def configuration(*args: Any, project: str, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            repo_name=project, knowledge_repo=project,
            default_repo=SimpleNamespace(anchor=str(callers[project])),
        )

    def machine_source(base: str | Path, *, project: str) -> AcquisitionReport[str]:
        assert Path(base) == callers[project]
        return AcquisitionReport("native-machine", str(local[project]), (
            SourceObservation(str(local[project]), "native-machine", ScanAuthority.COMPLETE),
        ))

    def activation(*, home: Path, project_root: Path) -> SimpleNamespace:
        assert home == config._home() and project_root in callers.values()
        return SimpleNamespace(
            authority=ScanAuthority.COMPLETE, findings=(), plugin_names=None, decisions={},
            active={"sample@fixture": SimpleNamespace(
                name="sample", source="sample@fixture",
                live_roots=(SimpleNamespace(root=plugin),),
            )},
        )

    monkeypatch.setattr(config, "load_config", configuration)
    monkeypatch.setattr(machine_config, "machine_config_root_report", machine_source)
    monkeypatch.setattr(state_root, "resolve_state_root", lambda cfg, **kwargs: (
        SimpleNamespace(bound=True, path=str(knowledge[cfg.knowledge_repo]))
    ))
    monkeypatch.setattr(guarded_anchors, "resolve_active_plugins", activation)
    assert guarded_anchors.refresh(callers.values())["published"] == 2

    def rows(name: str) -> dict[str, dict[str, Any]]:
        result = reader.read_map(callers[name], root)
        assert result.status == "ready", result.reason
        return {row["name"]: row for row in result.roots}

    first, second = rows("first"), rows("second")
    assert first["target"]["delegate"] == "agent-codespaces"
    assert first["target"]["locus"]["preferred"] == "machine:exact-first"
    assert second["target"]["delegate"] == "agent-bridge"
    assert second["target"]["locus"]["preferred"] == "machine:global"
    assert "knowledge-only" in first and "knowledge-only" not in second
    assert "plugin-only" in first and "plugin-only" in second
    assert related.remove_related(knowledge["first"], "knowledge-only")
    assert "knowledge-only" not in rows("first")
    assert rows("second") == second
    assert related.remove_related(local["first"], "target")
    assert rows("first")["target"]["delegate"] == "agent-bridge"
    assert rows("first")["target"]["locus"]["preferred"] == "machine:global"
    assert "plugin-only" in rows("first")
    original_stat = os.stat

    def unreadable_global(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if isinstance(path, (str, Path)) and Path(path) == root / "related.yaml":
            raise PermissionError("synthetic unreadable machine-wide policy")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", unreadable_global)
    with pytest.raises(guarded_anchors.GuardPublicationError, match="unreadable-source"):
        guarded_anchors.refresh()
    assert all(reader.read_map(caller, root).status == "unusable" for caller in callers.values())
    monkeypatch.setattr(os, "stat", original_stat)
    assert guarded_anchors.refresh()["published"] == 2
    assert rows("second") == second
    assert rows("first")["target"]["locus"]["preferred"] == "machine:global"


def test_installed_runtime_reads_its_shipped_map_without_published_wrappers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import config as cfg, guarded_anchors

    package = tmp_path / "site-packages" / "agent_worktrees"
    assets = package / "_runtime_assets" / "scripts"
    assets.mkdir(parents=True)
    (assets / "guarded_anchor_map.py").write_text("ORIGIN = 'runtime-assets'\n", encoding="utf-8")
    install_dir = tmp_path / "install"
    (install_dir / "bin").mkdir(parents=True)  # resolvers-only publication: no guard map in bin/
    monkeypatch.setattr(guarded_anchors, "__file__", str(package / "guarded_anchors.py"))
    monkeypatch.setattr(cfg, "install_dir", lambda: install_dir)

    assert guarded_anchors._reader().ORIGIN == "runtime-assets"
