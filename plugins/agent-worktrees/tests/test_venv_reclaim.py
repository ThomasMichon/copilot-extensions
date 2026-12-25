"""Checkout-local test venvs during whole-checkout disposal.

Recognized, untracked and Git-ignored venv roots are removed first, while the
checkout's Git root is intact. Anything else in a test root is preserved and
holds the checkout.
"""

from __future__ import annotations

import os
import stat
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import cleanup_reap, git_ops, procs, tracking, venv_reclaim


def _venv(path: Path) -> Path:
    (path / "Lib" / "site-packages").mkdir(parents=True)
    (path / "Scripts").mkdir()
    (path / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    (path / "Lib" / "site-packages" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    return path


def _repo(path: Path, ignore: str = ".test-venvs/\n.test-runs/\n") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / ".gitignore").write_text(ignore, encoding="utf-8")
    return path


def _commit(repo: Path, *paths: str) -> None:
    subprocess.run(["git", "-C", str(repo), "add", "-f", *paths], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "commit", "-q", "-m", "fixture"],
        check=True,
    )


def test_recognition_accepts_venvs_groups_and_runner_metadata(tmp_path: Path) -> None:
    root = tmp_path / ".test-venvs"
    first = _venv(root / "plugin-a")
    second = _venv(root / "windows" / "plugin-b")
    (root / ".gitignore").write_text("*\n", encoding="utf-8")
    assert sorted(venv_reclaim.disposable_venvs(root) or []) == sorted([first, second])
    assert venv_reclaim.recognized_roots(tmp_path) == [root]
    assert venv_reclaim.data_blocker(tmp_path) is None


@pytest.mark.parametrize("intruder", [
    "loose.xml", "reports", "not-a-venv/data.txt", "env/logs",
    "env/capture.json", "env/Lib/reports/session.json", "env/notes",
])
def test_recognition_refuses_anything_that_is_not_a_venv(tmp_path: Path, intruder: str) -> None:
    root = tmp_path / ".test-venvs"
    _venv(root / "env")
    target = root / intruder
    if target.suffix:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("evidence", encoding="utf-8")
    else:
        target.mkdir(parents=True, exist_ok=True)
    assert venv_reclaim.disposable_venvs(root) is None
    assert venv_reclaim.recognized_roots(tmp_path) == []
    assert venv_reclaim.unrecognized_roots(tmp_path) == [root]


def test_ignored_test_run_content_is_expendable_not_a_data_blocker(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    result = repo / ".test-runs" / "reports" / "result.json"
    result.parent.mkdir(parents=True)
    result.write_text("{}", encoding="utf-8")
    assert venv_reclaim.data_blocker(repo) is None
    assert venv_reclaim.predelete_blocker(repo) is None
    assert not (repo / ".test-runs").exists()


def test_remove_tree_clears_read_only_files_and_keeps_the_marker_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _venv(tmp_path / ".test-venvs" / "env")
    locked = env / "Lib" / "site-packages" / "mod.py"
    os.chmod(locked, stat.S_IREAD)
    venv_reclaim.remove_tree(env)
    assert not env.exists()

    env = _venv(tmp_path / ".test-venvs" / "env")
    real_remove = venv_reclaim._remove_file

    def locked_module(path: str) -> None:
        if path.endswith("mod.py"):
            raise PermissionError(path)
        real_remove(path)

    monkeypatch.setattr(venv_reclaim, "_remove_file", locked_module)
    with pytest.raises(OSError):
        venv_reclaim.remove_tree(env)
    # pyvenv.cfg goes last, so a partly removed venv stays recognized.
    assert (env / "pyvenv.cfg").exists()
    assert venv_reclaim.recognized_roots(tmp_path) == [tmp_path / ".test-venvs"]


def test_untracked_and_ignored_requires_both(tmp_path: Path) -> None:
    ignored = _repo(tmp_path / "ignored")
    _venv(ignored / ".test-venvs" / "env")
    assert venv_reclaim.untracked_and_ignored(ignored, ".test-venvs")

    tracked = _repo(tmp_path / "tracked")
    _venv(tracked / ".test-venvs" / "env")
    _commit(tracked, ".test-venvs/env/pyvenv.cfg")
    assert not venv_reclaim.untracked_and_ignored(tracked, ".test-venvs")

    unignored = _repo(tmp_path / "unignored", ignore="")
    _venv(unignored / ".test-venvs" / "env")
    assert not venv_reclaim.untracked_and_ignored(unignored, ".test-venvs")

    plain = tmp_path / "plain"
    _venv(plain / ".test-venvs" / "env")
    assert not venv_reclaim.untracked_and_ignored(plain, ".test-venvs")


@pytest.mark.parametrize("selector", ["GIT_INDEX_FILE", "GIT_DIR"])
def test_untracked_and_ignored_ignores_inherited_git_selectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selector: str,
) -> None:
    tracked = _repo(tmp_path / "tracked")
    _venv(tracked / ".test-venvs" / "env")
    _commit(tracked, ".test-venvs/env/pyvenv.cfg")
    other = _repo(tmp_path / "other")
    monkeypatch.setenv(selector, str(tmp_path / "empty.index") if selector == "GIT_INDEX_FILE" else str(other / ".git"))
    # The inherited selector hides the tracked venv from an unisolated probe.
    hidden = subprocess.run(["git", "ls-files", "--", ".test-venvs/"], cwd=tracked, capture_output=True, text=True)
    assert hidden.stdout == ""
    assert not venv_reclaim.untracked_and_ignored(tracked, ".test-venvs")


def test_predelete_removes_all_untracked_ignored_entries_and_preserves_tracked_and_unignored(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo", ignore=".test-venvs/\n.test-runs/\nbuild/\n.effort-agenda/\n")
    _venv(repo / ".test-venvs" / "env")
    nested = repo / "tools" / ".test-runs" / "run-1" / "report.json"
    nested.parent.mkdir(parents=True)
    nested.write_text("{}", encoding="utf-8")
    build_out = repo / "build" / "artifact.bin"
    build_out.parent.mkdir(parents=True)
    build_out.write_bytes(b"123")
    unignored = repo / "scratch-notes.txt"
    unignored.write_text("keep me", encoding="utf-8")
    fixture = _venv(repo / ".test-runs" / "env")
    _commit(repo, ".test-runs/env/pyvenv.cfg")

    assert venv_reclaim.predelete_blocker(repo) is None
    assert not (repo / ".test-venvs").exists()
    assert not (repo / "tools" / ".test-runs").exists()
    assert not (repo / "build").exists()
    # Force-added tracked file inside ignored dir stays intact; unignored untracked file stays intact.
    assert (fixture / "pyvenv.cfg").exists()
    assert unignored.exists()


def test_predelete_never_removes_effort_agenda_even_when_gitignored(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo", ignore=".test-runs/\n.effort-agenda/\n")
    (repo / ".test-runs" / "a.txt").parent.mkdir(parents=True)
    (repo / ".test-runs" / "a.txt").write_text("x", encoding="utf-8")
    agenda = repo / ".effort-agenda"
    agenda.mkdir()
    (agenda / "agenda.db").write_text("keep", encoding="utf-8")
    blocker = venv_reclaim.predelete_blocker(repo)
    assert blocker and ".effort-agenda" in blocker
    assert (agenda / "agenda.db").exists() and (repo / ".test-runs" / "a.txt").exists()


def test_predelete_reports_a_root_it_cannot_remove(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "repo")
    env = _venv(repo / ".test-venvs" / "env")

    def locked(path: str | Path) -> None:
        raise PermissionError(str(path))

    monkeypatch.setattr(venv_reclaim, "remove_tree", locked)
    blocker = venv_reclaim.predelete_blocker(repo)
    assert blocker and "could not be removed" in blocker and "Git root intact" in blocker
    assert (env / "pyvenv.cfg").exists()


def test_predelete_fails_closed_when_git_ignored_enumeration_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    env = _venv(repo / ".test-venvs" / "env")
    monkeypatch.setattr(
        git_ops, "git",
        lambda *a, **k: SimpleNamespace(returncode=128, stdout="", stderr="fatal"),
    )
    blocker = venv_reclaim.predelete_blocker(repo)
    assert blocker and "cannot enumerate Git-ignored paths" in blocker and "Git root intact" in blocker
    assert (env / "pyvenv.cfg").exists()


def test_expendable_ignored_paths_ignores_inherited_git_selectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    _venv(repo / ".test-venvs" / "env")
    _commit(repo, ".test-venvs/env/pyvenv.cfg")
    other = _repo(tmp_path / "other")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    paths = venv_reclaim.expendable_ignored_paths(repo)
    assert paths is not None
    # Because .test-venvs/env/pyvenv.cfg is tracked, .test-venvs itself must not be listed as a whole root.
    assert (repo / ".test-venvs") not in paths


def test_expendable_ignored_paths_fails_closed_on_lstat_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    env = _venv(repo / ".test-venvs" / "env")
    real_lstat = venv_reclaim._lstat_strict

    def denied_target(path: str | Path) -> os.stat_result | None:
        if Path(path).name == ".test-venvs":
            raise PermissionError("access denied")
        return real_lstat(path)

    monkeypatch.setattr(venv_reclaim, "_lstat_strict", denied_target)
    assert venv_reclaim.expendable_ignored_paths(repo) is None
    blocker = venv_reclaim.predelete_blocker(repo)
    assert blocker and "cannot enumerate Git-ignored paths" in blocker
    assert (env / "pyvenv.cfg").exists()


def test_expendable_ignored_paths_disables_fsmonitor_and_batches_ls_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo", ignore="cache-*/\n")
    for idx in range(12):
        folder = repo / f"cache-{idx:02d}-padding"
        folder.mkdir()
        (folder / "blob.txt").write_text("x", encoding="utf-8")

    real_git = git_ops.git
    calls: list[tuple[Any, ...]] = []

    def spy_git(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(git_ops, "git", spy_git)
    monkeypatch.setattr(venv_reclaim, "_LS_FILES_BATCH_CHARS", 60)
    assert venv_reclaim.predelete_blocker(repo) is None
    assert not any(repo.glob("cache-*"))
    assert len(calls) >= 3  # 1 status + >=2 batched ls-files calls
    for args in calls:
        assert "-c" in args and "core.fsmonitor=false" in args


def _reap(record: tracking.WorktreeRecord, tmp_path: Path) -> tuple[int, list[str]]:
    info: Any = SimpleNamespace(state=SimpleNamespace(value="completed"))
    repo: Any = SimpleNamespace(anchor=str(tmp_path / "anchor"), default_branch="main")
    return cleanup_reap._reap_locked(record, info, repo, tmp_path)


@pytest.fixture
def reapable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_record: tracking.WorktreeRecord) -> tracking.WorktreeRecord:
    checkout = _repo(tmp_path / "checkout")
    monkeypatch.setattr(cleanup_reap, "retirement_blocker", lambda record: None)
    monkeypatch.setattr(cleanup_reap, "preservation_reason", lambda path: None)
    monkeypatch.setattr(procs, "checkout_retirement_blocker", lambda path: None)
    monkeypatch.setattr(git_ops, "remove_worktree", lambda *a, **k: pytest.fail("checkout must stay"))
    return replace(sample_record, worktree_path=str(checkout))


def test_cleanup_removes_ignored_test_run_content_before_git_worktree_remove(
    reapable: tracking.WorktreeRecord, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = Path(reapable.worktree_path)
    result = checkout / ".test-runs" / "reports" / "result.json"
    result.parent.mkdir(parents=True)
    result.write_text("{}", encoding="utf-8")
    seen: list[bool] = []

    class Removed(Exception):
        pass

    def remove(anchor: str, path: str, *args: Any, **kwargs: Any) -> bool:
        seen.append((Path(path) / ".test-runs").exists())
        raise Removed

    monkeypatch.setattr(git_ops, "remove_worktree", remove)
    with pytest.raises(Removed):
        _reap(reapable, tmp_path)
    assert seen == [False] and (checkout / ".git").exists()


def test_cleanup_defers_with_git_root_when_an_ignored_path_cannot_be_removed(
    reapable: tracking.WorktreeRecord, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = Path(reapable.worktree_path)
    env = _venv(checkout / ".test-venvs" / "env")

    def locked(path: str | Path) -> None:
        raise PermissionError(str(path))

    monkeypatch.setattr(venv_reclaim, "remove_tree", locked)
    failures, warnings = _reap(reapable, tmp_path)
    assert failures == 1 and "could not be removed" in warnings[0]
    assert (checkout / ".git").exists() and (env / "pyvenv.cfg").exists()


def test_cleanup_removes_test_venvs_before_the_git_worktree(
    reapable: tracking.WorktreeRecord, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = Path(reapable.worktree_path)
    _venv(checkout / ".test-venvs" / "env")
    seen: list[bool] = []

    class Removed(Exception):
        pass

    def remove(anchor: str, path: str, *args: Any, **kwargs: Any) -> bool:
        seen.append((Path(path) / ".test-venvs").exists())
        raise Removed

    monkeypatch.setattr(git_ops, "remove_worktree", remove)
    with pytest.raises(Removed):
        _reap(reapable, tmp_path)
    assert seen == [False] and (checkout / ".git").exists()


def test_cleanup_process_blocker_skips_ignored_predelete(
    reapable: tracking.WorktreeRecord, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _venv(Path(reapable.worktree_path) / ".test-venvs" / "env")
    monkeypatch.setattr(procs, "checkout_retirement_blocker", lambda path: "pid 7 (python.exe) uses it")
    monkeypatch.setattr(venv_reclaim, "predelete_blocker", lambda *a: pytest.fail("predelete must not run"))
    failures, warnings = _reap(reapable, tmp_path)
    assert failures == 1 and "pid 7" in warnings[0]


def test_cleanup_stops_before_git_remove_when_effort_agenda_appears_late(
    reapable: tracking.WorktreeRecord, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = Path(reapable.worktree_path)
    env = _venv(checkout / ".test-venvs" / "env")
    agenda = checkout / ".effort-agenda"
    real_gate = venv_reclaim.data_blocker

    def gate_then_write(path: str | Path) -> str | None:
        result = real_gate(path)
        agenda.mkdir()
        (agenda / "agenda.db").write_text("state", encoding="utf-8")
        return result

    monkeypatch.setattr(venv_reclaim, "data_blocker", gate_then_write)
    failures, warnings = _reap(reapable, tmp_path)
    assert failures == 1 and ".effort-agenda" in warnings[0]
    assert agenda.exists() and (env / "pyvenv.cfg").exists() and (checkout / ".git").exists()


def test_predelete_removes_nested_git_repo_and_ignored_siblings_beside_tracked_file(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo", ignore=".test-runs/\n.venv/\n")
    nested = repo / ".test-runs" / "subrepo"
    pack = nested / ".git" / "objects" / "pack" / "pack-abc.idx"
    pack.parent.mkdir(parents=True)
    pack.write_bytes(b"packdata")
    os.chmod(pack, stat.S_IREAD)
    (nested / "file.txt").write_text("nested", encoding="utf-8")

    # Force-add one tracked file inside .venv/ alongside untracked ignored siblings.
    venv_dir = repo / ".venv"
    venv_dir.mkdir()
    (venv_dir / "keep.txt").write_text("keep", encoding="utf-8")
    _commit(repo, ".venv/keep.txt")
    (venv_dir / "Scripts").mkdir()
    (venv_dir / "Scripts" / "python.exe").write_bytes(b"py")

    assert venv_reclaim.predelete_blocker(repo) is None
    assert not (repo / ".test-runs").exists()
    assert (venv_dir / "keep.txt").exists()
    assert not (venv_dir / "Scripts").exists()


def test_remove_tree_retries_windows_transient_sharing_violations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "transient-venv"
    target.mkdir()
    victim = target / "mod.pyd"
    victim.write_bytes(b"x")

    attempts = {"unlink": 0}
    real_unlink = os.unlink

    def flaky_unlink(path: str) -> None:
        if path.endswith("mod.pyd") and attempts["unlink"] < 2:
            attempts["unlink"] += 1
            err = PermissionError("sharing violation")
            setattr(err, "winerror", 32)
            raise err
        real_unlink(path)

    monkeypatch.setattr(
        venv_reclaim, "_is_windows_retry_error",
        lambda exc: getattr(exc, "winerror", None) == 32,
    )
    monkeypatch.setattr("agent_worktrees.venv_reclaim.os.unlink", flaky_unlink)
    monkeypatch.setattr("agent_worktrees.venv_reclaim.time.sleep", lambda _s: None)
    venv_reclaim.remove_tree(target)
    assert attempts["unlink"] == 2
    assert not target.exists()


def test_cleanup_fallback_completes_when_git_worktree_remove_deletes_git_root_partway(
    reapable: tracking.WorktreeRecord, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = Path(reapable.worktree_path)
    leftover = checkout / "leftover" / "stale.bin"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"leftover")

    def partial_git_remove(_anchor: str, path: str, *_a: Any, **_kw: Any) -> bool:
        # Simulate git worktree remove deleting .git before failing on a leftover file.
        venv_reclaim.remove_tree(Path(path) / ".git")
        return False

    pruned: list[tuple[Any, ...]] = []

    def spy_git(*args: Any, **kwargs: Any) -> Any:
        pruned.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(git_ops, "remove_worktree", partial_git_remove)
    monkeypatch.setattr(git_ops, "local_branch_exists", lambda *_a, **_kw: False)
    monkeypatch.setattr("agent_worktrees.cleanup_reap.permissions.merge_permissions", lambda *_a, **_kw: None)
    monkeypatch.setattr("agent_worktrees.cleanup_reap.permissions.remove_trusted_folder", lambda *_a, **_kw: None)
    monkeypatch.setattr("agent_worktrees.cleanup_reap.tracking.retire_record", lambda *_a, **_kw: True)
    monkeypatch.setattr("agent_worktrees.cleanup_reap.disposition_history.remove", lambda *_a, **_kw: None)
    monkeypatch.setattr("agent_worktrees.cleanup_reap.handoff_trace.remove_trace", lambda *_a, **_kw: None)
    monkeypatch.setattr("agent_worktrees.cleanup_reap.activity.log_event", lambda *_a, **_kw: None)
    real_git = git_ops.git

    def dispatch_git(*args: Any, **kwargs: Any) -> Any:
        if "prune" in args:
            return spy_git(*args, **kwargs)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(git_ops, "git", dispatch_git)
    failures, warnings = _reap(reapable, tmp_path)
    assert failures == 0, warnings
    assert not checkout.exists()
    assert any("worktree" in call and "prune" in call for call in pruned)


def test_cleanup_prunes_worktree_metadata_when_git_remove_deletes_dir_but_returns_false(
    reapable: tracking.WorktreeRecord, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = Path(reapable.worktree_path)

    def dir_gone_but_failed(_anchor: str, path: str, *_a: Any, **_kw: Any) -> bool:
        venv_reclaim.remove_tree(Path(path))
        return False

    pruned: list[tuple[Any, ...]] = []
    real_git = git_ops.git

    def dispatch_git(*args: Any, **kwargs: Any) -> Any:
        if "prune" in args:
            pruned.append(args)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return real_git(*args, **kwargs)

    monkeypatch.setattr(git_ops, "remove_worktree", dir_gone_but_failed)
    monkeypatch.setattr(git_ops, "local_branch_exists", lambda *_a, **_kw: False)
    monkeypatch.setattr("agent_worktrees.cleanup_reap.permissions.merge_permissions", lambda *_a, **_kw: None)
    monkeypatch.setattr("agent_worktrees.cleanup_reap.permissions.remove_trusted_folder", lambda *_a, **_kw: None)
    monkeypatch.setattr("agent_worktrees.cleanup_reap.tracking.retire_record", lambda *_a, **_kw: True)
    monkeypatch.setattr("agent_worktrees.cleanup_reap.disposition_history.remove", lambda *_a, **_kw: None)
    monkeypatch.setattr("agent_worktrees.cleanup_reap.handoff_trace.remove_trace", lambda *_a, **_kw: None)
    monkeypatch.setattr("agent_worktrees.cleanup_reap.activity.log_event", lambda *_a, **_kw: None)
    monkeypatch.setattr(git_ops, "git", dispatch_git)
    failures, warnings = _reap(reapable, tmp_path)
    assert failures == 0, warnings
    assert not checkout.exists()
    assert any("worktree" in call and "prune" in call for call in pruned)

