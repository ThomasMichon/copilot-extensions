"""Equivalent Windows file roots must not make published launchers stale."""
from __future__ import annotations

import json
import importlib
from pathlib import Path, PureWindowsPath
import os
import shutil
import subprocess
import sys

import pytest

_LIBS = Path(__file__).resolve().parents[1] / "libs"
sys.path.insert(0, str(_LIBS / "installer-engine"))
import runtime_application_binstubs
import runtime_application_install
from runtime_application_binstubs import _bootstrap_inside, global_binstubs
from runtime_application_install import _global_replacements

_READER = (
    Path(__file__).resolve().parents[1]
    / "libs/agent-procutil/src/agent_procutil/_short_runtime_slot.py"
)
_APPLICATION = {
    "commands": ["fixture-app"],
    "root_environment": "FIXTURE_APP_HOME",
    "default_directory": ".fixture-app",
}


def _short_sources(slot: Path) -> tuple[bytes, bytes]:
    renderer = Path(runtime_application_binstubs.__file__).read_bytes()
    reader = _READER.read_bytes()
    retained = slot / ".runtime-bootstrap"
    retained.mkdir()
    (slot / "runtime_application_binstubs.py").write_bytes(renderer)
    (retained / _READER.name).write_bytes(reader)
    return renderer, reader


def _slot(root: Path, version: str, *, short: bool, label: str) -> Path:
    if short:
        import hashlib

        physical = "~s-" + hashlib.sha256(version.encode("ascii")).hexdigest()[:24]
    else:
        physical = version
    slot = root / "versions" / physical
    slot.mkdir(parents=True)
    if short:
        recorded = str(slot)
        if os.name == "nt":
            recorded = "\\\\?\\UNC\\" + recorded[2:] if recorded.startswith("\\\\") else "\\\\?\\" + recorded
        (slot / ".runtime-slot-ownership.json").write_text(json.dumps({
            "schema": "copilot-extensions.runtime-slot-ownership",
            "version": 1,
            "runtime": {"root": recorded, "version": version},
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
def test_short_global_frontdoor_follows_current_and_preserves_lkg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str,
) -> None:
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
    first_version, second_version = "2.0+source.first", "2.0+source.second"
    _slot(root, "1.0", short=False, label="legacy")
    first = _slot(root, first_version, short=True, label="first")
    second = _slot(root, second_version, short=True, label="second")
    current = root / "current-version"
    lkg = root / "last-known-good"
    lkg.write_text("2.0+source.first\n", encoding="ascii")
    directory = tmp_path / "global bin"
    directory.mkdir()
    files = _global_replacements(first, _APPLICATION, directory, verified_short_sources=_short_sources(first))
    for path, content in files.items():
        path.write_bytes(content)
    frontdoor = directory / ("fixture-app" + suffix)
    if host == "cmd":
        invocation = subprocess.list2cmdline([str(frontdoor), "a value"])
        command: str | list[str] = f'"{prefix[0]}" /d /s /c "{invocation}"'
    else:
        command = [*prefix, str(frontdoor), "a value"]

    monkeypatch.syspath_prepend(str(_LIBS / "versioned-runtime"))
    monkeypatch.delenv("AGENT_BRIDGE_CONFIG_DIR", raising=False)
    runtime = importlib.import_module("versioned_runtime")
    publication = runtime._runtime_component("versioned_runtime_publication")

    def invoke() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command, cwd=tmp_path, env={**os.environ, "FIXTURE_APP_HOME": str(root)},
            capture_output=True, text=True, timeout=20,
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
        )

    # Exercise the actual selector writer, not a production short-slot activation.
    for version, label in (("1.0", "legacy"), (first_version, "first"), (second_version, "second")):
        with runtime._publication_lease(root):
            publication.publish_selectors(root, version, None, lambda *_: None)
        result = invoke()
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [label, "a value"]
        assert current.read_text(encoding="ascii").strip() == version
        assert lkg.read_text(encoding="ascii").strip() == "2.0+source.first"

    qualification = runtime_application_install._qualification()
    (second / "application.json").write_text(json.dumps({
        "name": "agent-bridge", "start": ["__source-start"],
    }), encoding="utf-8")
    # Model a proved pre-cutover failure without launching an application callback.
    token = b"fixture-attempt\n"
    attempt = root / ".startup-attempt"
    prior = (first_version + "\n").encode("ascii")
    selected = (second_version + "\n").encode("ascii")
    failure = qualification.ApplicationCommandFailed(runtime_application_install.STARTUP_ROLLED_BACK_EXIT_CODE)

    def rollback() -> None:
        qualification._rollback_failed_startup(
            runtime_application_install, failure, root=root, slot=second,
            runtime=runtime, publication=publication, selectors=(current, lkg),
            selector_before={current: prior, lkg: prior}, selector_forms=(selected,),
            replacements=files, written={}, previous={}, attempt_marker=attempt, attempt_token=token,
        )

    attempt.write_bytes(b"other-attempt\n")
    rollback()
    assert current.read_bytes() == selected and lkg.read_bytes() == prior
    assert attempt.read_bytes() == b"other-attempt\n"
    result = invoke()
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["second", "a value"]

    attempt.write_bytes(token)
    with pytest.raises(runtime_application_install.ApplicationStartupRolledBack) as rolled_back:
        rollback()
    assert rolled_back.value.restored == first_version
    assert current.read_bytes() == lkg.read_bytes() == prior and not attempt.exists()
    assert all(path.read_bytes() == content for path, content in files.items())
    result = invoke()
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["first", "a value"]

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


@pytest.mark.parametrize("member", ["none", "runtime_application_binstubs.py", ".runtime-bootstrap/_short_runtime_slot.py"])
def test_short_global_renderer_requires_verified_sources(tmp_path: Path, member: str) -> None:
    slot = _slot(tmp_path / "app", "2.0", short=True, label="short")
    sources = _short_sources(slot)
    if member != "none":
        path = slot / member
        path.write_bytes(path.read_bytes() + b"\n# changed after source verification\n")
    with pytest.raises(ValueError, match="verified"):
        _global_replacements(
            slot, _APPLICATION, tmp_path / "bin",
            verified_short_sources=sources if member != "none" else None,
        )


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink fixture")
def test_short_global_renderer_refuses_a_bootstrap_link_into_the_application(tmp_path: Path) -> None:
    root = tmp_path / "app"
    root.mkdir()
    slot_owned = root / "not-a-bootstrap"
    slot_owned.touch()
    external = tmp_path / "linked-bootstrap"
    external.symlink_to(slot_owned)
    with pytest.raises(ValueError, match="external bootstrap"):
        global_binstubs(
            "fixture-app", "FIXTURE_APP_HOME", ".fixture-app", root=root,
            short_selector=(external, _READER.read_text(encoding="utf-8")),
        )


@pytest.mark.parametrize(("root", "extended"), [
    (r"C:\fixture app", r"\\?\C:\fixture app"),
    (r"\\example\fixture app\install", r"\\?\UNC\example\fixture app\install"),
])
def test_short_global_bootstrap_containment_checks_mixed_windows_spellings(
    root: str, extended: str,
) -> None:
    ordinary = PureWindowsPath(root)
    verbatim = PureWindowsPath(extended)
    assert _bootstrap_inside(verbatim / "python.exe", ordinary)
    assert _bootstrap_inside(ordinary / "python.exe", verbatim)
    assert not _bootstrap_inside(verbatim.with_name(verbatim.name + "-other") / "python.exe", ordinary)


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
