"""Cleanup of the copies left by the retired static instruction publisher."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Callable, cast

import pytest

from agent_worktrees import local_cache_refresh as lcr, static_instructions as si

_GIT = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false"]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        [*_GIT, "-C", str(root), *args], check=True, capture_output=True, text=True,
    ).stdout


def _repo(path: Path, *, commit: bool = False) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    if commit:
        (path / "README.md").write_text("fixture\n", encoding="utf-8")
        _git(path, "add", "README.md")
        _git(path, "commit", "-q", "-m", "fixture")
    return path


def _exclude(root: Path) -> Path:
    return root / ".git" / "info" / "exclude"


def _write(path: Path, content: str = "copy\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _link_directory(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        pytest.skip("directory links are unavailable")
    import _winapi

    create_junction = cast(Callable[[str, str], None], getattr(_winapi, "CreateJunction"))
    try:
        create_junction(str(target), str(link))
    except OSError:
        pytest.skip("directory junctions are unavailable")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_removes_untracked_copies_and_only_the_exact_exclude_rule(tmp_path: Path, newline: str) -> None:
    root = _repo(tmp_path / "repo")
    namespace = root / si.NAMESPACE
    _write(namespace / "market" / "plugin" / "fallback.local.instructions.md")
    _write(namespace / "market" / "other" / "fallback.local.instructions.md")
    hand_authored = _write(root / ".github" / "instructions" / "team.instructions.md")
    original = newline.join([
        "# git ls-files --others --exclude-from=.git/info/exclude",
        "*.log",
        f"{si.EXCLUDE_RULE}extra",
        "",
        si.EXCLUDE_RULE,
        "build/",
    ]) + newline
    _exclude(root).write_bytes(original.encode("utf-8"))

    result = si.cleanup(root)

    assert (result.removed, result.exclude_removed, result.failures) == (2, True, [])
    assert not namespace.exists()
    assert hand_authored.is_file()
    expected = original.replace(si.EXCLUDE_RULE + newline, "", 1)
    assert _exclude(root).read_bytes() == expected.encode("utf-8")
    again = si.cleanup(root)
    assert (again.removed, again.exclude_removed, again.failures) == (0, False, [])
    assert _exclude(root).read_bytes() == expected.encode("utf-8")


def test_preserves_tracked_and_staged_deleted_files(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo", commit=True)
    namespace = root / si.NAMESPACE
    tracked = _write(namespace / "tracked.md")
    removed_from_index = _write(namespace / "staged" / "deleted.md")
    _git(root, "add", "-f", "--", str(tracked), str(removed_from_index))
    _git(root, "commit", "-q", "-m", "tracked copies")
    _git(root, "rm", "-q", "--cached", "--", str(removed_from_index))
    untracked = _write(namespace / "staged" / "untracked.md")
    rule = f"{si.EXCLUDE_RULE}\n".encode("utf-8")
    _exclude(root).write_bytes(rule)

    result = si.cleanup(root)

    assert (result.removed, result.failures) == (1, [])
    assert not untracked.exists()
    assert tracked.read_text(encoding="utf-8") == "copy\n"
    assert removed_from_index.is_file()
    assert _exclude(root).read_bytes() == rule


def test_missing_namespace_and_non_checkouts_are_quiet_no_ops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(si, "_git", lambda *a, **k: pytest.fail("must not run Git"))
    plain = tmp_path / "plain"
    plain.mkdir()
    assert si.cleanup(plain) == si.CleanupResult()
    root = _repo(tmp_path / "repo")
    content = b"*.log\r\nbuild/\r\n"
    _exclude(root).write_bytes(content)
    assert si.cleanup(root) == si.CleanupResult()
    assert _exclude(root).read_bytes() == content


def test_never_follows_links_out_of_the_namespace(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    keep = _write(outside / "keep.md")
    root = _repo(tmp_path / "repo")
    rule = f"{si.EXCLUDE_RULE}\n".encode("utf-8")
    _exclude(root).write_bytes(rule)
    namespace = root / si.NAMESPACE
    namespace.parent.mkdir(parents=True)
    _link_directory(namespace, outside)

    linked = si.cleanup(root)

    assert linked.removed == 0 and linked.failures
    assert keep.is_file() and _exclude(root).read_bytes() == rule
    os.unlink(namespace) if namespace.is_symlink() else os.rmdir(namespace)
    namespace.mkdir()
    _link_directory(namespace / "nested", outside)
    copy = _write(namespace / "copy.md")

    nested = si.cleanup(root)

    assert (nested.removed, nested.failures) == (1, [])
    assert not copy.exists() and keep.is_file()
    assert os.path.lexists(namespace / "nested")
    assert _exclude(root).read_bytes() == rule


def test_shared_exclude_rule_waits_for_every_worktree(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo", commit=True)
    sibling = tmp_path / "sibling"
    _git(root, "worktree", "add", "-q", "--detach", str(sibling))
    rule = f"{si.EXCLUDE_RULE}\n".encode("utf-8")
    _exclude(root).write_bytes(rule)
    _write(root / si.NAMESPACE / "copy.md")
    _write(sibling / si.NAMESPACE / "copy.md")

    first = si.cleanup(root)
    assert (first.removed, first.exclude_removed, first.failures) == (1, False, [])
    assert _exclude(root).read_bytes() == rule

    second = si.cleanup(sibling)
    assert (second.removed, second.exclude_removed, second.failures) == (1, True, [])
    assert _exclude(root).read_bytes() == b""


def test_removes_only_retired_publisher_metadata(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo")
    metadata = root / ".git" / "agent-worktrees-local-guidance"
    for name in ("owners.json", "publication.json", "pair-pending", "request.json"):
        _write(metadata / name, "{}\n")

    assert si.cleanup(root).failures == []

    assert sorted(path.name for path in metadata.iterdir()) == ["request.json"]


def test_refresh_reports_cleanup_failures_as_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _repo(tmp_path / "repo")
    monkeypatch.setattr(si, "cleanup", lambda *a, **k: si.CleanupResult(2, failures=["fixture refused"]))

    result = lcr.refresh_local_cache(root)

    assert (result.status, result.removed, result.warnings, result.blocking) == ("ready", 2, 1, 0)
    assert result.detail == "fixture refused" and result.restart_required is False
