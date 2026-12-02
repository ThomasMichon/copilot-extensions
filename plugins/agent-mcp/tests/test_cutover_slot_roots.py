"""Installation-root spelling checks for agent_mcp.cutover."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_mcp import cutover as _cutover


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length spelling")
def test_installation_root_accepts_extended_length_spelling(tmp_path: Path) -> None:
    root = tmp_path / "install"
    root.mkdir()
    assert _cutover._same_directory(root, Path("\\\\?\\" + str(root.resolve())))
    assert not _cutover._same_directory(root, tmp_path / "other")


def test_installation_root_refuses_relative_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "install"
    root.mkdir()
    monkeypatch.chdir(tmp_path)
    assert not _cutover._same_directory(Path("install"), root)
    assert not _cutover._same_directory(root, Path("install"))


def test_installation_root_refuses_unresolvable_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def symlink_loop(self: Path, strict: bool = False) -> Path:
        raise RuntimeError(f"Symlink loop from {self!r}")

    root = tmp_path / "install"
    root.mkdir()
    monkeypatch.setattr(Path, "resolve", symlink_loop)
    assert not _cutover._same_directory(root, root)
