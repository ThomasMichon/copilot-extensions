from __future__ import annotations

import os
from pathlib import Path
import sys
from types import ModuleType

import pytest

pytestmark = pytest.mark.guard
PACKAGE = "1.2.3-dev4"
SOURCE = f"{PACKAGE}+source.{'0' * 39}1.{'0' * 15}2"


def _installed_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from agent_codespaces import source_build

    root = tmp_path / "runtime"
    slot = root / "versions" / SOURCE
    bootstrap = slot / ".runtime-bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "versioned_runtime.py").write_text("FIXTURE_SLOT = True\n")

    def slot_identity(runtime: ModuleType, home: Path, name: str) -> str | None:
        return str(home / "versions" / name)

    monkeypatch.setattr(sys, "prefix", str(slot))
    monkeypatch.setattr(source_build, "__file__", str(slot / "lib" / "source_build.py"))
    monkeypatch.setattr(source_build, "_owner_slot_identity", slot_identity)
    return root


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length spelling")
def test_owner_capture_accepts_extended_length_root_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_codespaces import source_build

    root = _installed_slot(tmp_path, monkeypatch)
    plain = source_build.capture_owner_runtime(root)
    extended = source_build.capture_owner_runtime(Path("\\\\?\\" + str(root.resolve())))
    assert plain is not None and extended is not None
    assert extended.identity == plain.identity
    assert extended.root == plain.root


def test_owner_capture_refuses_relative_root_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_codespaces import source_build

    root = _installed_slot(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    assert source_build.capture_owner_runtime(root) is not None
    assert source_build.capture_owner_runtime(Path("runtime")) is None


def test_owner_root_comparison_refuses_unresolvable_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_codespaces import source_build

    def symlink_loop(self: Path, strict: bool = False) -> Path:
        raise RuntimeError(f"Symlink loop from {self!r}")

    monkeypatch.setattr(Path, "resolve", symlink_loop)
    assert not source_build._same_root(tmp_path, tmp_path)