"""Equivalent Windows file roots must not make published launchers stale."""
from __future__ import annotations

import json
from pathlib import Path
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libs" / "installer-engine"))
import runtime_application_binstubs
from runtime_application_binstubs import global_binstubs
from runtime_application_install import _global_replacements

_READER = (
    Path(__file__).resolve().parents[1]
    / "libs/agent-procutil/src/agent_procutil/_short_runtime_slot.py"
)


def _slot(root: Path, version: str, *, short: bool, label: str) -> Path:
    if short:
        import hashlib

        physical = "~s-" + hashlib.sha256(version.encode("ascii")).hexdigest()[:24]
    else:
        physical = version
    slot = root / "versions" / physical
    slot.mkdir(parents=True)
    if short:
        (slot / ".runtime-slot-ownership.json").write_text(json.dumps({
            "schema": "copilot-extensions.runtime-slot-ownership",
            "version": 1,
            "runtime": {"root": str(slot), "version": version},
        }), encoding="utf-8")
    (slot / "fixture-app.sh").write_text(
        f"#!/bin/sh\nprintf '%s\\n' '{label}' \"$@\"\n", encoding="utf-8",
    )
    (slot / "fixture-app.sh").chmod(0o700)
    (slot / "fixture-app.ps1").write_text(
        f"'{label}'\n$args | ForEach-Object {{ $_ }}\nexit 0\n", encoding="utf-8",
    )
    (slot / "fixture-app.cmd").write_bytes(
        f"@echo off\r\necho {label}\r\necho %~1\r\nexit /b 0\r\n".encode("ascii"),
    )
    return slot


@pytest.mark.parametrize("host", ["sh", "powershell", "cmd"])
def test_short_global_frontdoor_follows_current_and_preserves_lkg(tmp_path: Path, host: str) -> None:
    if host == "cmd":
        entry = os.environ.get("COMSPEC") if os.name == "nt" else None
        prefix = [entry, "/d", "/c"] if entry else []
        suffix = ".cmd"
    elif host == "powershell":
        entry = shutil.which("pwsh") or shutil.which("powershell")
        prefix = [entry, "-NoProfile", "-NonInteractive", "-File"] if entry else []
        suffix = ".ps1"
    else:
        entry = shutil.which("sh")
        prefix = [entry] if entry else []
        suffix = ".sh"
    if not prefix:
        pytest.skip(f"{host} launcher host is unavailable")

    root = tmp_path / "application"
    _slot(root, "1.0", short=False, label="legacy")
    first = _slot(root, "2.0+source.first", short=True, label="first")
    second = _slot(root, "2.0+source.second", short=True, label="second")
    current = root / "current-version"
    lkg = root / "last-known-good"
    lkg.write_text("2.0+source.first\n", encoding="ascii")
    directory = tmp_path / "global bin"
    directory.mkdir()
    shutil.copyfile(
        runtime_application_binstubs.__file__, first / "runtime_application_binstubs.py",
    )
    retained = first / ".runtime-bootstrap"
    retained.mkdir()
    shutil.copyfile(_READER, retained / _READER.name)
    files = _global_replacements(first, {
        "commands": ["fixture-app"],
        "root_environment": "FIXTURE_APP_HOME",
        "default_directory": ".fixture-app",
    }, directory)
    for path, content in files.items():
        path.write_bytes(content)
    command = [*prefix, str(directory / ("fixture-app" + suffix)), "a value"]

    def invoke() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command, cwd=tmp_path, env={**os.environ, "FIXTURE_APP_HOME": str(root)},
            capture_output=True, text=True, timeout=20,
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
        )

    for version, label in [
        ("1.0", "legacy"), ("2.0+source.first", "first"),
        ("2.0+source.second", "second"), (lkg.read_text(encoding="ascii").strip(), "first"),
    ]:
        current.write_text(version + "\n", encoding="ascii")
        result = invoke()
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [label, "a value"]
        assert current.read_text(encoding="ascii").strip() == version
        assert lkg.read_text(encoding="ascii").strip() == "2.0+source.first"

    current.write_text(second.name + "\n", encoding="ascii")
    rejected = invoke()
    assert rejected.returncode != 0 and not rejected.stdout
    current.write_text("2.0+source.second\n", encoding="ascii")
    receipt = second / ".runtime-slot-ownership.json"
    with receipt.open("rb") as stream:
        original = stream.read()
    receipt.write_text("{}", encoding="ascii")
    rejected = invoke()
    assert rejected.returncode != 0 and not rejected.stdout
    receipt.write_bytes(original)
    _slot(root, "2.0+source.second", short=False, label="ambiguous")
    rejected = invoke()
    assert rejected.returncode != 0 and not rejected.stdout
    assert lkg.read_text(encoding="ascii").strip() == "2.0+source.first"
    assert first.is_dir() and second.is_dir()


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell fixture")
def test_legacy_frontdoor_dispatches_without_a_bootstrap_interpreter(tmp_path: Path) -> None:
    root = tmp_path / "application"
    _slot(root, "1.0", short=False, label="legacy")
    (root / "current-version").write_text("1.0\n", encoding="ascii")
    command = tmp_path / "fixture-app.sh"
    files = global_binstubs("fixture-app", "FIXTURE_APP_HOME", ".fixture-app", root=root)
    command.write_text(files[command.name], encoding="utf-8")
    path = tmp_path / "commands"
    path.mkdir()
    cat = shutil.which("cat")
    assert cat is not None
    (path / "cat").symlink_to(cat)
    result = subprocess.run(
        ["/bin/sh", str(command), "a value"], cwd=tmp_path,
        env={"PATH": str(path), "HOME": str(tmp_path), "FIXTURE_APP_HOME": str(root)},
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["legacy", "a value"]


@pytest.mark.parametrize("ordinary,extended", [
    (r"C:\fixture app", r"\\?\C:\fixture app"),
    (r"\\server\share\fixture app", r"\\?\UNC\server\share\fixture app"),
])
def test_global_launchers_share_one_windows_file_root_spelling(
    ordinary: str, extended: str,
) -> None:
    expected = global_binstubs(
        "fixture-app", "FIXTURE_APP_HOME", ".fixture-app", root=Path(ordinary),
    )
    assert global_binstubs(
        "fixture-app", "FIXTURE_APP_HOME", ".fixture-app", root=Path(extended),
    ) == expected


def test_other_device_namespaces_keep_the_explicit_root_binding() -> None:
    root = Path(r"\\?\GLOBALROOT\Device\HarddiskVolume1\fixture")
    rendered = global_binstubs(
        "fixture-app", "FIXTURE_APP_HOME", ".fixture-app", root=root,
    )
    assert str(root) in rendered["fixture-app.ps1"]

@pytest.mark.parametrize("value", [
    r"\\?\C:\apps\fixture.",
    r"\\?\C:\apps\fixture ",
    r"\\?\C:\apps\NUL",
    r"\\?\C:\apps\com1.log",
    r"\\?\C:\apps\NUL .log",
    r"\\?\C:\apps\CONIN$",
    "\\\\?\\C:\\apps\\COM\u00b9",
    r"\\?\C:\apps\fixture\..\other",
    r"\\?\C:\apps\fixture:stream",
    r"\\?\UNC\server\share\fixture.",
    r"\\?\UNC\server\share\fixture ",
    r"\\?\UNC\server\share\LPT2.txt",
])
def test_extended_only_names_keep_the_explicit_root_binding(value: str) -> None:
    root = Path(value)
    rendered = global_binstubs(
        "fixture-app", "FIXTURE_APP_HOME", ".fixture-app", root=root,
    )
    assert str(root) in rendered["fixture-app.ps1"]
    assert f'set "FIXTURE_APP_HOME={root}"' in rendered["fixture-app.cmd"]


@pytest.mark.skipif(os.name != "nt", reason="native Windows CMD front door")
@pytest.mark.parametrize("deep", [False, True])
def test_extended_file_root_reaches_the_selected_cmd_slot(tmp_path: Path, deep: bool) -> None:
    root = tmp_path / "application"
    if deep:
        for index in range(6):
            root = root / (f"segment{index}" + "x" * 42)
    native = Path("\\\\?\\" + str(root))
    slot = native / "versions" / "1.0"
    slot.mkdir(parents=True)
    (native / "current-version").write_text("1.0\n", encoding="ascii")
    (slot / "fixture-app.cmd").write_bytes(b"@echo off\r\necho fixture-attached\r\n")
    front_door = tmp_path / "fixture-app.cmd"
    front_door.write_bytes(global_binstubs(
        "fixture-app", "FIXTURE_APP_HOME", ".fixture-app", root=native,
    )["fixture-app.cmd"].encode("utf-8"))
    result = subprocess.run(
        [os.environ["COMSPEC"], "/d", "/c", str(front_door)], cwd=tmp_path,
        env={key: value for key, value in os.environ.items() if key.upper() != "FIXTURE_APP_HOME"},
        capture_output=True, text=True, timeout=10, check=True,
        creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW")),
    )
    assert result.stdout.strip() == "fixture-attached"
