"""Application selection uses owner-rendered selectors and inert private slots."""

from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
from typing import Any, cast

import pytest

from agent_machines import manager_application_selection as application
from agent_machines import manager_selection as selection

ROOT = Path(__file__).resolve().parents[3]


def launcher(root: Path, platform: str) -> bytes:
    owner = runpy.run_path(str(ROOT / "libs/installer-engine/runtime_application_binstubs.py"))
    suffix = ".cmd" if platform == "nt" else ""
    return cast(bytes, owner["global_binstubs"](
        "worktree-manager", "WORKTREE_MANAGER_ROOT", ".worktree-manager", root=root,
    )["worktree-manager" + suffix].encode("utf-8"))


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    home = tmp_path.resolve() / "profile's % space"
    root = home / ".worktree-manager"
    generation = "1.2.3+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    slot = root / "versions" / generation
    slot.mkdir(parents=True)
    (root / "current-version").write_text(generation + "\n", encoding="utf-8")
    (slot / "pyproject.toml").write_text(
        '[project]\nname = "uv-application-copilot-extensions-worktree-manager"\n'
        'version = "1.2.3"\n', encoding="utf-8",
    )
    (slot / "application.json").write_text(json.dumps({
        "name": "worktree-manager", "module": "worktree_manager.__main__:console_entry",
        "commands": ["worktree-manager", "worktree-manager-install"],
        "root_environment": "WORKTREE_MANAGER_ROOT", "default_directory": ".worktree-manager",
        "construction": {"runtime_version": generation, "payload_hash": "d" * 64},
    }), encoding="utf-8")
    (slot / ".install-complete.json").write_text(json.dumps({
        "version": generation, "completed_at": "2026-01-01T00:00:00Z",
        "pid": 1, "payload_hash": "d" * 64,
    }), encoding="utf-8")
    for name in selection.BOOTSTRAP_FILES:
        path = slot / ".runtime-bootstrap" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text('raise RuntimeError("must not execute")\n', encoding="utf-8")
    python = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    python.write_bytes(b"not an executable runtime\n")
    python.chmod(0o755)
    (slot / ".venv/pyvenv.cfg").write_text(
        "include-system-site-packages = false\n", encoding="utf-8",
    )
    command = home / ".local/bin" / (
        "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    )
    command.parent.mkdir(parents=True)
    command.write_bytes(launcher(root, os.name))
    command.chmod(0o755)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    return home, slot, command


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_current_owner_renderings_are_recognized_without_ignoring_the_root(
    tmp_path: Path, platform: str,
) -> None:
    root = tmp_path / "profile's % space" / ".worktree-manager"
    content = launcher(root, platform)
    assert application.recognized_launcher(content, root, platform=platform)
    assert not application.recognized_launcher(content, root.parent / "other", platform=platform)
    assert not application.recognized_launcher(content + b"\n", root, platform=platform)


def test_application_selection_is_read_only_and_pins_the_nested_interpreter(
    installed: tuple[Path, Path, Path],
) -> None:
    home, slot, command = installed
    before = {path: path.read_bytes() for path in home.rglob("*") if path.is_file()}
    observed = selection.read_manager_selection(home)
    selection.require_same_selection(observed, home)
    assert observed.version == "1.2.3"
    assert observed.command == str(command)
    assert observed.invocation == (
        str(slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")),
        "-I", "-S", "-B", "-X", "utf8",
        str(slot / ".runtime-bootstrap/runtime_launcher.py"), "-m", "worktree_manager",
    )
    assert not (slot / "payload").exists() and not (slot / "src").exists()
    assert {path: path.read_bytes() for path in home.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("ambient", ["different", "missing"])
def test_root_bound_application_does_not_depend_on_ambient_home(
    installed: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, ambient: str,
) -> None:
    home, slot, _ = installed
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT")
    for key in ("HOME", "USERPROFILE"):
        if ambient == "missing":
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, str(home.parent / "other-home"))
    observed = selection.read_manager_selection(home)
    assert observed.root == slot.parent.parent and observed.version == "1.2.3"


@pytest.mark.parametrize("override", ["relative", "~/.worktree-manager", "other-root"])
def test_application_override_still_must_name_the_observed_root(
    installed: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, override: str,
) -> None:
    home, _, _ = installed
    value = str(home / override) if override == "other-root" else override
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", value)
    with pytest.raises(selection.ManagerSelectionRefused, match="root"):
        selection.read_manager_selection(home)


@pytest.mark.parametrize("separator", [".", "+"])
@pytest.mark.parametrize("completion_current", [False, True])
def test_repaired_application_keeps_its_original_construction_identity(
    installed: tuple[Path, Path, Path], separator: str, completion_current: bool,
) -> None:
    home, original, _ = installed
    repaired = original.with_name(original.name + separator + "repair." + "e" * 32)
    original.rename(repaired)
    (repaired.parent.parent / "current-version").write_text(repaired.name + "\n", encoding="utf-8")
    if completion_current:
        marker = repaired / ".install-complete.json"
        record = json.loads(marker.read_bytes())
        record["version"] = repaired.name
        marker.write_text(json.dumps(record), encoding="utf-8")
        observed = selection.read_manager_selection(home)
        assert observed.version == "1.2.3"
        assert Path(observed.invocation[0]).is_relative_to(repaired)
    else:
        with pytest.raises(selection.ManagerSelectionRefused, match="completion refused"):
            selection.read_manager_selection(home)


@pytest.mark.parametrize("part", [
    "application.json", "pyproject.toml", ".venv/pyvenv.cfg",
    ".runtime-bootstrap/runtime_launcher.py", "interpreter", "command",
])
def test_changed_application_inputs_invalidate_the_observation(
    installed: tuple[Path, Path, Path], part: str,
) -> None:
    home, slot, command = installed
    observed = selection.read_manager_selection(home)
    path = (
        Path(observed.invocation[0]) if part == "interpreter"
        else command if part == "command" else slot / part
    )
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(selection.ManagerGenerationChanged):
        selection.require_same_selection(observed, home)


@pytest.mark.parametrize("field,value", [
    ("name", "other"), ("module", "other.main:run"), ("module", []),
    ("root_environment", "OTHER_ROOT"), ("default_directory", ".other"),
    ("commands", ["other"]), ("commands", ["worktree-manager", "worktree-manager"]),
    ("commands", ["worktree-manager", []]), ("construction", {}),
    ("construction", {"runtime_version": "9.9.9", "payload_hash": "d" * 64}),
    ("construction", {"runtime_version": "1.2.3", "payload_hash": "invalid"}),
])
def test_application_identity_must_agree_with_the_selection(
    installed: tuple[Path, Path, Path], field: str, value: Any,
) -> None:
    home, slot, _ = installed
    path = slot / "application.json"
    record = json.loads(path.read_bytes())
    record[field] = value
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(selection.ManagerSelectionRefused, match="application"):
        selection.read_manager_selection(home)


@pytest.mark.parametrize("content", [b"{}", b"[]", b"{", b"\xff", b'{"name":1,"name":2}'])
def test_malformed_application_cannot_fall_back_to_another_layout(
    installed: tuple[Path, Path, Path], content: bytes,
) -> None:
    home, slot, _ = installed
    (slot / "application.json").write_bytes(content)
    with pytest.raises(selection.ManagerSelectionRefused):
        selection.read_manager_selection(home)


def test_application_completion_must_match_its_declaration(
    installed: tuple[Path, Path, Path],
) -> None:
    home, slot, _ = installed
    path = slot / ".install-complete.json"
    record = json.loads(path.read_bytes())
    record["payload_hash"] = "e" * 64
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(selection.ManagerSelectionRefused, match="completion refused"):
        selection.read_manager_selection(home)


@pytest.mark.parametrize("part", [
    ".venv/pyvenv.cfg", ".runtime-bootstrap/runtime_launcher.py", "interpreter",
])
def test_missing_application_inputs_cannot_select_another_environment(
    installed: tuple[Path, Path, Path], part: str,
) -> None:
    home, slot, _ = installed
    observed = selection.read_manager_selection(home)
    path = Path(observed.invocation[0]) if part == "interpreter" else slot / part
    path.unlink()
    with pytest.raises(selection.ManagerSelectionRefused):
        selection.read_manager_selection(home)


@pytest.mark.parametrize("excessive", [False, True])
def test_application_declaration_keeps_its_owners_four_mebibyte_bound(
    installed: tuple[Path, Path, Path], excessive: bool,
) -> None:
    home, slot, _ = installed
    path = slot / "application.json"
    content = path.read_bytes()
    length = (4 << 20) + 1 if excessive else (2 << 20) + 1
    path.write_bytes(content + b" " * (length - len(content)))
    if excessive:
        with pytest.raises(selection.ManagerSelectionRefused, match="selection file"):
            selection.read_manager_selection(home)
    else:
        assert selection.read_manager_selection(home).version == "1.2.3"
