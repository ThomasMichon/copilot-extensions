"""Direct selection observations use inert files, never an installed Manager."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from agent_machines import manager_selection as selection


@pytest.fixture
def manager_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path.resolve() / "home"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(home / ".worktree-manager"))
    return home


def install(home: Path, *, retained: bool = False, generation: str = "1.2.3") -> Path:
    root = home / ".worktree-manager"
    slot = root / "versions" / generation
    payload = slot / "payload" if retained else slot
    package = payload / "src" / "worktree_manager"
    package.mkdir(parents=True)
    (root / "current-version").write_text(generation + "\n", encoding="utf-8")
    (payload / "pyproject.toml").write_text(
        '[project]\nversion = "1.2.3"\n', encoding="utf-8",
    )
    (package / "__init__.py").write_text(
        '__version__ = "1.2.3"\nraise RuntimeError("must not import")\n', encoding="utf-8",
    )
    (package / "__main__.py").write_text(
        'raise RuntimeError("must not execute")\n', encoding="utf-8",
    )
    if retained:
        (slot / ".install-complete.json").write_text(json.dumps({
            "version": generation, "completed_at": "2026-01-01T00:00:00Z",
            "pid": 1, "payload_hash": "a" * 64,
        }), encoding="utf-8")
        for name in (
            "runtime_launcher.py", "versioned_runtime.py", "versioned_runtime_leases.py",
            "versioned_runtime_source.py", "versioned_runtime_identity.py",
            "versioned_runtime_construction.py", "versioned_runtime_publication.py",
        ):
            path = slot / ".runtime-bootstrap" / name
            path.parent.mkdir(exist_ok=True)
            path.write_text('raise RuntimeError("must not execute")\n', encoding="utf-8")
        python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir()
        python.write_bytes(b"not an executable runtime\n")
        python.chmod(0o755)
        stub = (
            selection.RETAINED_WINDOWS_SELECTION_STUB if os.name == "nt"
            else selection.RETAINED_POSIX_SELECTION_STUB
        )
    else:
        (slot / ".install-complete").write_bytes(b"")
        stub = selection.WINDOWS_SELECTION_STUB if os.name == "nt" else selection.POSIX_SELECTION_STUB
    command = home / ".local/bin" / (
        "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    )
    command.parent.mkdir(parents=True, exist_ok=True)
    command.write_bytes(stub.encode("utf-8"))
    command.chmod(0o755)
    return slot


@pytest.mark.parametrize("retained", [False, True])
def test_complete_selection_is_read_only(manager_home: Path, retained: bool) -> None:
    slot = install(manager_home, retained=retained)
    before = {path: path.read_bytes() for path in manager_home.rglob("*") if path.is_file()}
    observed = selection.read_manager_selection(manager_home)
    selection.require_same_selection(observed, manager_home)
    assert observed.root == manager_home / ".worktree-manager"
    assert observed.version == "1.2.3"
    if retained:
        python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        assert observed.invocation == (
            str(python), "-I", "-S", "-B", "-X", "utf8",
            str(slot / ".runtime-bootstrap/runtime_launcher.py"), "-m", "worktree_manager",
        )
    else:
        assert observed.invocation == (observed.command,)
    assert {path: path.read_bytes() for path in manager_home.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("generation", [
    "1.2.3+source." + "a" * 40 + "." + "b" * 16,
    "1.2.3.source." + "a" * 64 + "." + "b" * 16 + ".repair." + "c" * 32,
])
def test_retained_generation_suffix_keeps_declared_version(
    manager_home: Path, generation: str,
) -> None:
    install(manager_home, retained=True, generation=generation)
    assert selection.read_manager_selection(manager_home).version == "1.2.3"


@pytest.mark.parametrize("case", [
    "completion", "marker", "payload-version", "project-version", "foreign-stub", "encoding",
])
def test_incomplete_or_disagreeing_selection_is_refused(manager_home: Path, case: str) -> None:
    slot = install(manager_home)
    if case == "completion":
        (slot / ".install-complete").unlink()
    elif case == "marker":
        (slot.parent.parent / "current-version").write_text("../escape", encoding="utf-8")
    elif case == "payload-version":
        (slot / "src/worktree_manager/__init__.py").write_text(
            '__version__ = "9.9.9"\n', encoding="utf-8",
        )
    elif case == "project-version":
        (slot / "pyproject.toml").write_text('version = "9.9.9"\n', encoding="utf-8")
    elif case == "foreign-stub":
        command = next((manager_home / ".local/bin").iterdir())
        command.write_bytes(b"unknown launcher\n")
    else:
        (slot.parent.parent / "current-version").write_bytes(b"\xff")
    with pytest.raises(selection.ManagerSelectionRefused):
        selection.read_manager_selection(manager_home)


@pytest.mark.parametrize("contents", [
    "[]", "{}", "{",
    '{"version":"1.2.3","completed_at":"","pid":true,"payload_hash":"a"}',
    '{"version":"1.2.3","version":"1.2.3","completed_at":"","pid":1,"payload_hash":"a"}',
    '{"version":"9.9.9","completed_at":"","pid":1,"payload_hash":"a"}',
])
def test_retained_completion_must_describe_generation(manager_home: Path, contents: str) -> None:
    slot = install(manager_home, retained=True)
    (slot / ".install-complete.json").write_text(contents, encoding="utf-8")
    with pytest.raises(selection.ManagerSelectionRefused, match="completion refused"):
        selection.read_manager_selection(manager_home)


def test_nonstandard_root_is_not_a_legacy_fallback(
    manager_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(manager_home / "custom"))
    with pytest.raises(selection.ManagerSelectionRefused, match="standard user-local"):
        selection.read_manager_selection(manager_home)
    assert not manager_home.exists()


def test_supplied_home_and_policy_root_expand_together(
    manager_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(manager_home)
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT")
    monkeypatch.setenv("HOME", str(manager_home))
    monkeypatch.setenv("USERPROFILE", str(manager_home))
    assert selection.read_manager_selection(Path("~")).root == manager_home / ".worktree-manager"


@pytest.mark.parametrize("part", ["current-version", "versions/1.2.3/src"])
def test_links_are_not_selected(manager_home: Path, part: str) -> None:
    install(manager_home)
    path = manager_home / ".worktree-manager" / part
    target = path.with_name(path.name + "-real")
    path.rename(target)
    try:
        path.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        pytest.skip(f"symbolic links are unavailable: {exc}")
    with pytest.raises(selection.ManagerSelectionRefused, match="linked or reparsed"):
        selection.read_manager_selection(manager_home)


def test_reparse_attribute_is_refused(
    manager_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(manager_home)
    original = Path.lstat
    root = manager_home / ".worktree-manager"

    def lstat(path: Path) -> os.stat_result:
        info = original(path)
        if path == root:
            return cast(os.stat_result, SimpleNamespace(
                st_mode=info.st_mode, st_file_attributes=selection._FILE_ATTRIBUTE_REPARSE_POINT,
            ))
        return info

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(selection.ManagerSelectionRefused, match="linked or reparsed"):
        selection.read_manager_selection(manager_home)


@pytest.mark.parametrize("part", [
    "current-version", "versions/1.2.3/.install-complete.json",
    "versions/1.2.3/payload/src/worktree_manager/__main__.py",
    "versions/1.2.3/.runtime-bootstrap/runtime_launcher.py", "command", "interpreter",
])
def test_changed_inputs_invalidate_observation(manager_home: Path, part: str) -> None:
    slot = install(manager_home, retained=True)
    observed = selection.read_manager_selection(manager_home)
    if part == "command":
        path = Path(observed.command)
    elif part == "interpreter":
        path = Path(observed.invocation[0])
    else:
        path = slot.parent.parent / part
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(selection.ManagerGenerationChanged):
        selection.require_same_selection(observed, manager_home)


def test_selector_change_during_inspection_is_refused(
    manager_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(manager_home)
    original = selection._regular_bytes
    marker = manager_home / ".worktree-manager/current-version"
    reads = 0

    def read(path: Path, *, directory: bool = False) -> tuple[bytes, os.stat_result]:
        nonlocal reads
        if path == marker:
            reads += 1
            if reads == 3:
                marker.write_text("9.9.9\n", encoding="utf-8")
        return original(path, directory=directory)

    monkeypatch.setattr(selection, "_regular_bytes", read)
    with pytest.raises(selection.ManagerGenerationChanged, match="during inspection"):
        selection.read_manager_selection(manager_home)


@pytest.mark.parametrize("part", [
    ".runtime-bootstrap/versioned_runtime.py", "payload/src/worktree_manager/__main__.py",
    "interpreter",
])
def test_missing_retained_inputs_are_not_legacy(
    manager_home: Path, part: str,
) -> None:
    slot = install(manager_home, retained=True)
    observed = selection.read_manager_selection(manager_home)
    path = Path(observed.invocation[0]) if part == "interpreter" else slot / part
    path.unlink()
    with pytest.raises(selection.ManagerSelectionRefused):
        selection.read_manager_selection(manager_home)
    with pytest.raises(selection.ManagerGenerationChanged, match="became unavailable"):
        selection.require_same_selection(observed, manager_home)


def test_oversized_input_is_refused(manager_home: Path) -> None:
    slot = install(manager_home)
    (slot / ".install-complete").write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    with pytest.raises(selection.ManagerSelectionRefused, match="invalid Manager selection file"):
        selection.read_manager_selection(manager_home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX retained interpreter link contract")
def test_retained_interpreter_link_target_is_observed(manager_home: Path) -> None:
    slot = install(manager_home, retained=True)
    python = slot / "bin/python"
    target = manager_home / "base-python"
    python.rename(target)
    python.symlink_to(target)
    observed = selection.read_manager_selection(manager_home)
    assert observed.invocation[0] == str(python)
    target.write_bytes(b"changed base interpreter\n")
    with pytest.raises(selection.ManagerGenerationChanged):
        selection.require_same_selection(observed, manager_home)


@pytest.mark.parametrize("change", ["missing", "content", "linked"])
def test_required_identity_helper_is_observed(manager_home: Path, change: str) -> None:
    slot = install(manager_home, retained=True)
    observed = selection.read_manager_selection(manager_home)
    helper = slot / ".runtime-bootstrap/versioned_runtime_identity.py"
    if change == "missing":
        helper.unlink()
    elif change == "content":
        helper.write_bytes(b"changed retention identity helper\n")
    else:
        target = helper.with_name("identity-real.py")
        helper.rename(target)
        try:
            helper.symlink_to(target)
        except OSError as exc:
            pytest.skip(f"symbolic links are unavailable: {exc}")
    with pytest.raises(selection.ManagerGenerationChanged):
        selection.require_same_selection(observed, manager_home)


@pytest.mark.parametrize("marker", [b"1.2.3 ", b" 1.2.3\n", b"1.2.3\t\n", b"\n1.2.3\n"])
def test_marker_whitespace_cannot_redirect_legacy_command(manager_home: Path, marker: bytes) -> None:
    slot = install(manager_home)
    (slot.parent.parent / "current-version").write_bytes(marker)
    with pytest.raises(selection.ManagerSelectionRefused, match="current-version"):
        selection.read_manager_selection(manager_home)


@pytest.mark.parametrize("prefix", ["1.2.3", "1.2.3+source." + "a" * 40 + "." + "b" * 16])
@pytest.mark.parametrize("repair", ["", ".repair." + "c" * 32])
def test_closed_wheel_profile_version_is_recognized(
    manager_home: Path, prefix: str, repair: str,
) -> None:
    install(manager_home, retained=True, generation=prefix + ".profile." + "d" * 16 + repair)
    assert selection.read_manager_selection(manager_home).version == "1.2.3"


@pytest.mark.parametrize(("project", "accepted"), [
    ('[project]\nversion = "1.2.3" # package version\n', True),
    ('[project]\nversion = "1.2.3"\n[tool.example]\nversion = "9.9.9"\n', True),
    ('[tool.example]\nversion = "1.2.3"\n', False),
    ('[project]\nversion = "1.2.3"\ninvalid = [\n', False),
])
def test_project_version_uses_parsed_toml(
    manager_home: Path, project: str, accepted: bool,
) -> None:
    slot = install(manager_home)
    (slot / "pyproject.toml").write_text(project, encoding="utf-8")
    if accepted:
        assert selection.read_manager_selection(manager_home).version == "1.2.3"
    else:
        with pytest.raises(selection.ManagerSelectionRefused, match="project"):
            selection.read_manager_selection(manager_home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher uses HOME, not USERPROFILE")
@pytest.mark.parametrize("retained", [False, True])
def test_differing_posix_home_variables_do_not_select_another_root(
    manager_home: Path, monkeypatch: pytest.MonkeyPatch, retained: bool,
) -> None:
    install(manager_home, retained=retained)
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT")
    monkeypatch.setenv("USERPROFILE", str(manager_home))
    monkeypatch.setenv("HOME", str(manager_home.parent / "other-home"))
    with pytest.raises(selection.ManagerSelectionRefused, match="root"):
        selection.read_manager_selection()
    with pytest.raises(selection.ManagerSelectionRefused, match="root"):
        selection.read_manager_selection(manager_home)


@pytest.mark.parametrize("retained", [False, True])
def test_literal_override_must_address_observed_root(
    manager_home: Path, monkeypatch: pytest.MonkeyPatch, retained: bool,
) -> None:
    install(manager_home, retained=retained)
    monkeypatch.setenv("HOME", str(manager_home))
    monkeypatch.setenv("USERPROFILE", str(manager_home))
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", "~/.worktree-manager")
    with pytest.raises(selection.ManagerSelectionRefused, match="root"):
        selection.read_manager_selection(manager_home)


@pytest.mark.parametrize(("init", "accepted"), [
    ('"""\n__version__ = "1.2.3"\n"""\n', False),
    ('def decoy():\n    __version__ = "1.2.3"\n', False),
    ('__version__ = "1.2.3"\n__version__ = "9.9.9"\n', False),
    ('__version__ = "1.2.3"\ninvalid = [\n', False),
    ('__version__ = "1.2.3" # package version\n', True),
    ('__version__: str = "1.2.3"\n', True),
])
def test_payload_version_is_a_top_level_literal(
    manager_home: Path, init: str, accepted: bool,
) -> None:
    slot = install(manager_home)
    (slot / "src/worktree_manager/__init__.py").write_text(init, encoding="utf-8")
    if accepted:
        assert selection.read_manager_selection(manager_home).version == "1.2.3"
    else:
        with pytest.raises(selection.ManagerSelectionRefused, match="payload"):
            selection.read_manager_selection(manager_home)
