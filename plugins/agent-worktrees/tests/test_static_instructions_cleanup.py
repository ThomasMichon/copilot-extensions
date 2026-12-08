"""Cleanup of the copies left by the retired static instruction publisher."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import time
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
    # Spaces, non-ASCII and (where allowed) quotes make plain porcelain output quote the path.
    sibling = tmp_path / ("sibling \u00e9 \u00fc" if os.name == "nt" else 'sibling "\u00e9"\t\u00fc')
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


def test_worktree_listing_reads_nul_separated_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A line break inside a path can only be listed verbatim with -z.
    sibling = tmp_path / "line\nbreak \u00e9"
    calls: list[tuple[str, ...]] = []

    def listing(root: Path, *args: str, deadline: float | None) -> bytes:
        calls.append(args)
        return (
            b"worktree " + os.fsencode(str(tmp_path / "repo")) + b"\0HEAD 0\0detached\0\0"
            + b"worktree " + os.fsencode(str(sibling)) + b"\0HEAD 0\0detached\0\0"
        )

    states: list[Path] = []

    def namespace_state(path: Path) -> str:
        states.append(path)
        return "directory"

    monkeypatch.setattr(si, "_git", listing)
    monkeypatch.setattr(si, "_namespace_state", namespace_state)

    assert si._other_worktree_has_namespace(tmp_path / "repo", deadline=None) is True
    assert calls == [("worktree", "list", "--porcelain", "-z")]
    assert states == [sibling]


def test_files_tracked_after_the_listing_are_never_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _repo(tmp_path / "repo", commit=True)
    namespace = root / si.NAMESPACE
    stale = _write(namespace / "stale.md")
    became = _write(namespace / "became.md")
    late = namespace / "late.md"
    original = si._tracked
    lookups = 0

    def tracked(root_path: Path, *, deadline: float | None) -> set[str]:
        nonlocal lookups
        lookups += 1
        result = original(root_path, deadline=deadline)
        if lookups == 1:
            # Another process stages files after the first lookup but before deletion.
            _write(late)
            _git(root, "add", "-f", "--", str(became), str(late))
        return result

    monkeypatch.setattr(si, "_tracked", tracked)

    result = si.cleanup(root)

    assert (result.removed, result.failures) == (1, [])
    assert not stale.exists()
    assert became.is_file() and late.is_file()
    assert lookups == 2


def test_cleanup_stops_when_the_index_keeps_changing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _repo(tmp_path / "repo", commit=True)
    copy = _write(root / si.NAMESPACE / "copy.md")
    original = si._tracked

    def tracked(root_path: Path, *, deadline: float | None) -> set[str]:
        result = original(root_path, deadline=deadline)
        readme = root / "README.md"
        readme.write_text(readme.read_text(encoding="utf-8") + "change\n", encoding="utf-8")
        _git(root, "add", "README.md")
        return result

    monkeypatch.setattr(si, "_tracked", tracked)

    result = si.cleanup(root)

    assert result.removed == 0 and copy.is_file()
    assert len(result.failures) == 1 and "index kept changing" in result.failures[0]


@pytest.mark.parametrize(
    ("platform", "owner", "deadline", "inherit"),
    [
        ("posix", "1", None, True),
        ("posix", "1", 60.0, False),
        ("posix", None, None, False),
        ("nt", "1", None, False),
    ],
)
def test_git_joins_an_owned_process_group_only_for_unbounded_posix_preparation(
    monkeypatch: pytest.MonkeyPatch, platform: str, owner: str | None, deadline: float | None, inherit: bool,
) -> None:
    from agent_worktrees import git_ops, push_timeout

    seen: list[object] = []

    def run_bounded(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen.append(kwargs["inherit_process_group"])
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(push_timeout, "run_bounded", run_bounded)
    monkeypatch.setattr(git_ops, "repository_identity_env", lambda: {})
    monkeypatch.setattr(si, "os", SimpleNamespace(name=platform, environ=os.environ))
    if owner is None:
        monkeypatch.delenv("WORKTREE_MANAGER_ENGINE_OWNS_PROCESS_GROUP", raising=False)
    else:
        monkeypatch.setenv("WORKTREE_MANAGER_ENGINE_OWNS_PROCESS_GROUP", owner)
    limit = None if deadline is None else time.monotonic() + deadline

    si._git(Path("repo"), "status", deadline=limit)

    assert seen == [inherit]


@pytest.mark.parametrize("owned", [True, False])
def test_git_timeout_defers_to_the_process_group_owner(
    monkeypatch: pytest.MonkeyPatch, owned: bool,
) -> None:
    from agent_worktrees import git_ops, push_timeout

    def run_bounded(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(argv, 1.0)

    monkeypatch.setattr(push_timeout, "run_bounded", run_bounded)
    monkeypatch.setattr(git_ops, "repository_identity_env", lambda: {})
    monkeypatch.setattr(si, "os", SimpleNamespace(name="posix", environ=os.environ))
    monkeypatch.setenv("WORKTREE_MANAGER_ENGINE_OWNS_PROCESS_GROUP", "1" if owned else "0")

    expected: type[BaseException] = SystemExit if owned else subprocess.TimeoutExpired
    with pytest.raises(expected):
        si._git(Path("repo"), "status", deadline=None)


def test_removes_only_retired_publisher_metadata(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo")
    metadata = root / ".git" / "agent-worktrees-local-guidance"
    for name in ("owners.json", "publication.json", "pair-pending", "request.json"):
        _write(metadata / name, "{}\n")

    assert si.cleanup(root).failures == []

    assert sorted(path.name for path in metadata.iterdir()) == ["request.json"]


def test_preserves_checked_out_submodule_contents(tmp_path: Path) -> None:
    source = _repo(tmp_path / "source", commit=True)
    root = _repo(tmp_path / "repo", commit=True)
    namespace = root / si.NAMESPACE
    retired = _write(namespace / "copy.md")
    submodule = namespace / "vendor"
    try:
        _git(
            root, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
            str(source), submodule.relative_to(root).as_posix(),
        )
    except subprocess.CalledProcessError as exc:
        pytest.skip(f"git submodule add is unavailable: {exc.stderr.strip()}")
    edited = submodule / "README.md"
    edited.write_text("local edit\n", encoding="utf-8")
    untracked_inside = _write(submodule / "notes.md")
    rule = f"{si.EXCLUDE_RULE}\n".encode("utf-8")
    _exclude(root).write_bytes(rule)

    result = si.cleanup(root)

    assert (result.removed, result.failures) == (1, [])
    assert not retired.exists()
    assert (submodule / ".git").is_file()
    assert edited.read_text(encoding="utf-8") == "local edit\n"
    assert untracked_inside.is_file()
    assert any("nested Git repository" in message for message in result.skipped)
    assert _exclude(root).read_bytes() == rule


@pytest.mark.parametrize("staged_deletion", [False, True])
def test_preserves_paths_below_a_gitlink_without_a_checkout(tmp_path: Path, staged_deletion: bool) -> None:
    root = _repo(tmp_path / "repo", commit=True)
    namespace = root / si.NAMESPACE
    populated = f"{si.NAMESPACE}/vendor"
    empty = f"{si.NAMESPACE}/empty"
    head = _git(root, "rev-parse", "HEAD").strip()
    for gitlink in (populated, empty):
        _git(root, "update-index", "--add", "--cacheinfo", f"160000,{head},{gitlink}")
    if staged_deletion:
        _git(root, "commit", "-q", "-m", "gitlinks")
        _git(root, "rm", "-q", "--cached", "--", populated, empty)
    kept = _write(root / populated / "inner" / "module.md")
    (root / empty).mkdir()
    retired = _write(namespace / "copy.md")

    result = si.cleanup(root)

    assert (result.removed, result.failures) == (1, [])
    assert not retired.exists()
    assert kept.is_file()
    assert (root / empty).is_dir()


def test_skips_a_namespace_inside_a_nested_repository(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo")
    copy = _write(root / si.NAMESPACE / "copy.md")
    _write(root / ".github" / "instructions" / ".git", "gitdir: elsewhere\n")
    rule = f"{si.EXCLUDE_RULE}\n".encode("utf-8")
    _exclude(root).write_bytes(rule)

    result = si.cleanup(root)

    assert (result.removed, result.exclude_removed, result.failures) == (0, False, [])
    assert copy.is_file() and _exclude(root).read_bytes() == rule
    assert len(result.skipped) == 1 and "nested Git repository" in result.skipped[0]


def test_keeps_files_in_a_repository_that_appears_during_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _repo(tmp_path / "repo")
    vendor = root / si.NAMESPACE / "vendor"
    module = _write(vendor / "module.md")
    original = si._tracked

    def tracked(root_path: Path, *, deadline: float | None) -> set[str]:
        result = original(root_path, deadline=deadline)
        # A submodule checkout finishes after the walk but before deletion.
        _write(vendor / ".git", "gitdir: elsewhere\n")
        return result

    monkeypatch.setattr(si, "_tracked", tracked)

    result = si.cleanup(root)

    assert (result.removed, result.failures) == (0, [])
    assert module.is_file()
    assert any("nested Git repository" in message for message in result.skipped)


def test_never_rewrites_an_exclude_file_through_a_linked_info_directory(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo")
    info = root / ".git" / "info"
    external = tmp_path / "external-info"
    info.rename(external)
    _link_directory(info, external)
    rule = f"{si.EXCLUDE_RULE}\n".encode("utf-8")
    (external / "exclude").write_bytes(rule)
    copy = _write(root / si.NAMESPACE / "copy.md")

    result = si.cleanup(root)

    assert (result.removed, result.exclude_removed, result.failures) == (1, False, [])
    assert not copy.exists()
    assert (external / "exclude").read_bytes() == rule
    assert len(result.skipped) == 1 and "info directory is a link" in result.skipped[0]


def test_never_rewrites_an_exclude_file_that_resolves_outside_the_git_directory(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo")
    external = _write(tmp_path / "external-exclude", f"{si.EXCLUDE_RULE}\n")
    _exclude(root).unlink()
    try:
        os.symlink(external, _exclude(root))
    except (OSError, NotImplementedError):
        pytest.skip("file links are unavailable")

    result = si.cleanup(root)

    assert (result.exclude_removed, result.failures) == (False, [])
    assert external.read_text(encoding="utf-8") == f"{si.EXCLUDE_RULE}\n"
    assert len(result.skipped) == 1 and "outside the Git directory" in result.skipped[0]


@pytest.mark.parametrize(
    "redirected",
    [".github/instructions", si.NAMESPACE, f"{si.NAMESPACE}/sub"],
)
def test_never_deletes_through_a_directory_redirected_during_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, redirected: str,
) -> None:
    root = _repo(tmp_path / "repo")
    namespace = root / si.NAMESPACE
    copy = _write(namespace / "sub" / "copy.md")
    empty = namespace / "sub" / "empty"
    empty.mkdir()
    directory = root / redirected
    outside = tmp_path / "outside"
    original = si._tracked

    def tracked(root_path: Path, *, deadline: float | None) -> set[str]:
        result = original(root_path, deadline=deadline)
        # A directory the walk collected becomes a link after the Git lookup.
        directory.rename(outside)
        _link_directory(directory, outside)
        return result

    monkeypatch.setattr(si, "_tracked", tracked)

    result = si.cleanup(root)

    assert (result.removed, result.failures) == (0, [])
    assert (outside / copy.relative_to(directory)).is_file()
    assert (outside / empty.relative_to(directory)).is_dir()
    redirections = [message for message in result.skipped if "no longer a plain directory" in message]
    assert len(redirections) == 1


def test_refresh_reports_cleanup_failures_as_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _repo(tmp_path / "repo")
    monkeypatch.setattr(si, "cleanup", lambda *a, **k: si.CleanupResult(
        2, failures=["fixture refused"], skipped=["fixture skipped"],
    ))

    result = lcr.refresh_local_cache(root)

    assert (result.status, result.removed, result.warnings, result.blocking) == ("ready", 2, 2, 0)
    assert result.detail == "fixture refused; fixture skipped" and result.restart_required is False
