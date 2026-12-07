"""Manager and Worktrees read the same install-footprint selector the same way."""
from __future__ import annotations

from pathlib import Path
import sys
from typing import Callable

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _source in (
    ROOT / "libs" / "agent-procutil" / "src",
    ROOT / "worktree-manager" / "src",
    ROOT / "plugins" / "agent-worktrees" / "src",
):
    if str(_source) not in sys.path:
        sys.path.insert(0, str(_source))

from agent_worktrees import app_footprint  # noqa: E402
from worktree_manager import application_footprints  # noqa: E402


def _manager(profile: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile))
    try:
        return application_footprints.install_footprint()
    except ValueError:
        return "invalid"


def _worktrees(profile: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    try:
        app_footprint._require_opt_in(profile)
    except ValueError as error:
        return "legacy" if "not enabled" in str(error) else "invalid"
    return "new"


READERS: dict[str, Callable[[Path, pytest.MonkeyPatch], str]] = {
    "manager": _manager,
    "worktrees": _worktrees,
}


def _selector(profile: Path, content: bytes) -> None:
    (profile / ".copilot-extensions").mkdir(parents=True, exist_ok=True)
    (profile / ".copilot-extensions" / "install-footprint").write_bytes(content)


def _link(link: Path, target: Path, *, directory: bool) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as error:  # Windows without symlink privilege
        pytest.skip(f"symlinks unavailable: {error}")


CONTENT = {
    "new": (b"new", "new"),
    "new-lf": (b"new\n", "new"),
    "new-crlf": (b"new\r\n", "new"),
    "legacy": (b"legacy", "legacy"),
    "legacy-lf": (b"legacy\n", "legacy"),
    "legacy-crlf": (b"legacy\r\n", "legacy"),
    "empty": (b"", "invalid"),
    "uppercase": (b"NEW", "invalid"),
    "trailing-space": (b"new ", "invalid"),
    "bom": (b"\xef\xbb\xbfnew", "invalid"),
    "two-newlines": (b"new\n\n", "invalid"),
    "two-crlf": (b"legacy\r\n\r\n", "invalid"),
    "oversized": (b"new\nxxxxxx", "invalid"),
}


@pytest.mark.parametrize("reader", sorted(READERS))
@pytest.mark.parametrize("case", list(CONTENT))
def test_selector_content(
    reader: str, case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content, expected = CONTENT[case]
    _selector(tmp_path, content)
    assert READERS[reader](tmp_path, monkeypatch) == expected


def _absent_profile(root: Path) -> Path:
    return root / "missing-profile"


def _absent_settings_directory(root: Path) -> Path:
    return root


def _absent_selector(root: Path) -> Path:
    (root / ".copilot-extensions").mkdir()
    return root


def _selector_is_directory(root: Path) -> Path:
    (root / ".copilot-extensions" / "install-footprint").mkdir(parents=True)
    return root


def _settings_is_file(root: Path) -> Path:
    (root / ".copilot-extensions").write_bytes(b"new")
    return root


def _selector_symlink(root: Path) -> Path:
    (root / ".copilot-extensions").mkdir()
    (root / "real").write_bytes(b"new")
    _link(root / ".copilot-extensions" / "install-footprint", root / "real", directory=False)
    return root


def _dangling_selector_symlink(root: Path) -> Path:
    (root / ".copilot-extensions").mkdir()
    _link(root / ".copilot-extensions" / "install-footprint", root / "missing", directory=False)
    return root


def _settings_symlink(root: Path) -> Path:
    _selector(root / "real", b"new")
    _link(root / ".copilot-extensions", root / "real" / ".copilot-extensions", directory=True)
    return root


LAYOUTS = [
    (_absent_profile, "legacy"),
    (_absent_settings_directory, "legacy"),
    (_absent_selector, "legacy"),
    (_selector_is_directory, "invalid"),
    (_settings_is_file, "invalid"),
    (_selector_symlink, "invalid"),
    (_dangling_selector_symlink, "invalid"),
    (_settings_symlink, "invalid"),
]


@pytest.mark.parametrize("reader", sorted(READERS))
@pytest.mark.parametrize(("layout", "expected"), LAYOUTS, ids=[f.__name__.strip("_") for f, _ in LAYOUTS])
def test_selector_layout(
    reader: str,
    layout: Callable[[Path], Path],
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = layout(tmp_path)
    assert READERS[reader](profile, monkeypatch) == expected


@pytest.mark.parametrize("reader", sorted(READERS))
def test_profile_under_symlinked_ancestor_is_honored(
    reader: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # e.g. /home -> /var/home: the profile's own ancestry belongs to the operator.
    _selector(tmp_path / "var" / "home" / "user", b"new")
    _link(tmp_path / "home", tmp_path / "var" / "home", directory=True)
    assert READERS[reader](tmp_path / "home" / "user", monkeypatch) == "new"
