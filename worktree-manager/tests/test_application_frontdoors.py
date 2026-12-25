"""Manager publishes every application command and its neutral setup together."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from worktree_manager import self_install as install


@pytest.fixture
def application(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    slot = tmp_path / "app" / "versions" / "1.2.3"
    slot.mkdir(parents=True)
    (slot / "application.json").write_text(json.dumps({
        "name": "worktree-manager",
        "commands": ["worktree-manager", "worktree-manager-install"],
    }), encoding="utf-8")
    shutil.copyfile(
        Path(__file__).resolve().parents[2] / "libs" / "installer-engine"
        / "runtime_application_binstubs.py",
        slot / "runtime_application_binstubs.py",
    )
    global_bin = tmp_path / "global"
    monkeypatch.setattr(install, "local_bin", lambda: global_bin)
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    return slot, global_bin


def test_full_publication_covers_all_commands_and_neutral_setup(
    application: tuple[Path, Path],
) -> None:
    slot, global_bin = application
    written = install._deploy_binstubs(application_slot=slot)
    app_bin = slot.parent.parent / "bin"
    variants = ("", ".sh", ".cmd", ".ps1")
    commands = ("worktree-manager", "worktree-manager-install")
    assert set(written) == {global_bin / (name + suffix) for name in commands for suffix in variants}
    assert {path.name for path in app_bin.iterdir()} == {
        name + suffix for name in (*commands, "setup") for suffix in variants
    }
    assert not install._binstubs_are_stale(application_slot=slot)
    neutral = app_bin / "setup.ps1"
    neutral.unlink()
    assert install._binstubs_are_stale(application_slot=slot)
    install._deploy_binstubs(application_slot=slot)
    assert not install._binstubs_are_stale(application_slot=slot)
    (global_bin / "worktree-manager-install.cmd").write_bytes(b"edited")
    assert install._binstubs_are_stale(application_slot=slot)


@pytest.mark.skipif(os.name != "nt", reason="native Windows profile ACLs")
@pytest.mark.parametrize("spelling", ("ordinary", "extended-destination", "extended-profile", "short-profile"))
def test_windows_profile_frontdoors_do_not_inherit_the_default_descriptor(
    application: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, spelling: str,
) -> None:
    from agent_procutil import _daemon_instance_owner as owner
    from worktree_manager._windows_paths import strip_extended_prefix

    slot, global_bin = application
    profile = global_bin.parent
    prefix = "\\\\?\\"
    home = Path(prefix + str(profile)) if spelling == "extended-profile" else profile
    if spelling == "short-profile":
        home = profile.parent / "PROFIL~1"
        read_identity = type(profile).stat

        def stat_alias(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            return read_identity(profile if strip_extended_prefix(path) == home else path,
                                 follow_symlinks=follow_symlinks)

        monkeypatch.setattr(type(profile), "stat", stat_alias)
    monkeypatch.setenv("USERPROFILE", str(home))
    registry = profile / "registry" / "providers"
    if spelling == "extended-destination":
        registry = Path(prefix + str(registry))
    monkeypatch.setenv(install.CONTROL_PLANE_PROVIDERS_DIR_ENV, str(registry))
    monkeypatch.setattr(install, "_expected_control_plane_provider_manifest", lambda *a, **k: {
        "provider": "example",
    })

    install._deploy_binstubs()
    install._deploy_binstubs(application_slot=slot)
    provider = install._write_control_plane_provider_manifest(root=slot.parent.parent)
    assert json.loads(provider.read_text(encoding="utf-8")) == {"provider": "example"}
    outputs = [provider, *install._expected_frontdoor_contents(slot)]
    before = {path: path.read_bytes() for path in outputs}

    def fail_after_frontdoors(_root: Path, _version: str, **options: Any) -> None:
        options["before_publish"]()
        raise RuntimeError("selector publication failed")

    monkeypatch.setattr(install._runtime_installer(), "activate", fail_after_frontdoors)
    with pytest.raises(RuntimeError, match="selector publication failed"):
        install._complete_candidate(
            SimpleNamespace(slot=slot, reused=False), slot, slot.parent.parent,
            previous=None, was_current=False,
        )
    assert {path: path.read_bytes() for path in outputs} == before

    user = owner._current_sids(os.getpid())[0]
    app_bin = slot.parent.parent / "bin"
    for path in (global_bin, app_bin, registry.parent, registry, *outputs):
        assert owner._path_owner_sid(path) == user
        assert _protected_dacl(path), f"{path} inherited its DACL"


def _protected_dacl(path: Path) -> bool:
    import ctypes as c
    from ctypes import wintypes as w

    native: Any = c
    security = native.WinDLL("advapi32", use_last_error=True)
    kernel = native.WinDLL("kernel32", use_last_error=True)
    security.GetNamedSecurityInfoW.argtypes = [
        w.LPWSTR, c.c_int, w.DWORD, w.LPVOID, w.LPVOID, w.LPVOID, w.LPVOID, c.POINTER(w.LPVOID),
    ]
    security.GetNamedSecurityInfoW.restype = w.DWORD
    security.GetSecurityDescriptorControl.argtypes = [w.LPVOID, c.POINTER(w.USHORT), c.POINTER(w.DWORD)]
    security.GetSecurityDescriptorControl.restype = w.BOOL
    kernel.LocalFree.argtypes = [w.LPVOID]
    kernel.LocalFree.restype = w.LPVOID
    descriptor, control, revision = w.LPVOID(), w.USHORT(), w.DWORD()
    assert security.GetNamedSecurityInfoW(str(path), 1, 4, None, None, None, None, c.byref(descriptor)) == 0
    try:
        assert security.GetSecurityDescriptorControl(descriptor, c.byref(control), c.byref(revision))
        return bool(control.value & 0x1000)
    finally:
        kernel.LocalFree(descriptor)


@pytest.mark.skipif(os.name != "nt", reason="native Windows profile ACLs")
def test_windows_external_card_and_root_local_launchers_keep_inherited_access(
    application: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot, _ = application
    profile = tmp_path / "profile"
    profile.mkdir()
    global_bin = profile / "bin"
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setattr(install, "local_bin", lambda: global_bin)
    monkeypatch.setenv(install.CONTROL_PLANE_PROVIDERS_DIR_ENV, str(tmp_path / "shared-registry"))

    install._deploy_binstubs(application_slot=slot)
    card = install._write_control_plane_provider_manifest(root=slot.parent.parent)
    for path in install._expected_frontdoor_contents(slot):
        assert _protected_dacl(path) == path.is_relative_to(profile)
    assert not _protected_dacl(card)


@pytest.mark.skipif(os.name != "nt", reason="native Windows profile ACLs")
def test_windows_profile_alias_destination_preserves_output_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import self_install_frontdoor_files as files
    from worktree_manager._windows_paths import strip_extended_prefix

    profile = tmp_path / "long user profile"
    alias = tmp_path / "LONGUS~1"
    case_sibling = tmp_path / "Long User Profile"
    external = tmp_path / "external"
    unreadable = tmp_path / "unreadable"
    profile.mkdir()
    external.mkdir()
    monkeypatch.setenv("USERPROFILE", str(profile))
    read_identity = type(profile).stat

    def stat_alias(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        ordinary = strip_extended_prefix(path)
        if ordinary == unreadable:
            raise PermissionError("test directory identity is unreadable")
        if ordinary == alias:
            path = profile
        elif ordinary.parts == case_sibling.parts:
            path = external
        return read_identity(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(type(profile), "stat", stat_alias)
    destination = alias / "new" / "provider.json"
    assert files._windows_profile_target(destination) == (destination, 2)
    assert not files.is_windows_profile_output(external / "provider.json")
    assert not files.is_windows_profile_output(case_sibling / "provider.json")
    with pytest.raises(PermissionError, match="identity is unreadable"):
        files.is_windows_profile_output(unreadable / "provider.json")


@pytest.mark.skipif(os.name != "nt", reason="native Windows profile ACLs")
def test_windows_profile_staging_uses_native_path_through_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import self_install_frontdoor_files as files

    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    parent = tmp_path / ("p" * max(1, 237 - len(str(tmp_path))))
    parent.mkdir()
    target = parent / "command.cmd"
    assert len(str(target)) < 260
    with files.staged_output(target, b"example") as stage:
        assert str(stage).startswith("\\\\?\\") and len(str(stage)) > 260
        install._replace_with_retry(stage, target)
    assert target.read_bytes() == b"example"
    assert not stage.exists()


def test_selected_older_launcher_api_is_a_replacement_gap_not_a_status_error(
    application: tuple[Path, Path],
) -> None:
    slot, _ = application
    (slot / "runtime_application_binstubs.py").write_text(
        "def global_binstubs(name, root_environment, default_directory, *, root=None):\n"
        "    return {name: 'legacy selected launcher\\n'}\n", encoding="utf-8",
    )
    assert install._binstubs_are_stale(application_slot=slot)


@pytest.fixture
def selected_application(
    application: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path]:
    slot, _ = application
    root = slot.parent.parent
    install._deploy_binstubs(application_slot=slot)
    (root / "current-version").write_text(slot.name + "\n", encoding="utf-8")
    monkeypatch.setattr(install, "_slot_package_version", lambda _slot: slot.name)
    monkeypatch.setattr(install, "_slot_is_complete", lambda _slot: True)
    monkeypatch.setattr(
        install, "_control_plane_provider_manifest_is_stale", lambda **_options: False,
    )
    assert not install.needs_install(slot.name, root)
    return application


@pytest.mark.parametrize("corrupt", [
    b'{"commands": [', b"\xff", b"[]",
    b'{"commands":[]}', b'{"commands":"worktree-manager"}',
    b'{"commands":[null]}', b'{"commands":["other"]}',
    b'{"commands":["worktree-manager","worktree-manager"]}',
])
def test_corrupt_selected_declaration_needs_replacement_but_cannot_be_published(
    selected_application: tuple[Path, Path], corrupt: bytes,
) -> None:
    slot, _ = selected_application
    root = slot.parent.parent
    outputs = install._expected_frontdoor_contents(slot)
    before = {path: path.read_bytes() for path in outputs}
    (slot / "application.json").write_bytes(corrupt)
    assert install.needs_install(slot.name, root)
    with pytest.raises(ValueError):
        install._deploy_binstubs(application_slot=slot)
    assert {path: path.read_bytes() for path in outputs} == before


@pytest.mark.parametrize("frontdoor", ["global", "command", "setup"])
def test_non_utf8_frontdoor_requires_replacement_and_valid_publication_repairs_it(
    selected_application: tuple[Path, Path], frontdoor: str,
) -> None:
    slot, global_bin = selected_application
    root = slot.parent.parent
    targets = {
        "global": global_bin / "worktree-manager.cmd",
        "command": root / "bin" / "worktree-manager-install.sh",
        "setup": root / "bin" / "setup.ps1",
    }
    targets[frontdoor].write_bytes(b"\xff")
    assert install.needs_install(slot.name, root)
    install._deploy_binstubs(application_slot=slot)
    assert not install.needs_install(slot.name, root)


@pytest.mark.parametrize(("helper", "error"), [
    ("def unfinished(", SyntaxError),
    ("import fixture_unavailable_selected_frontdoor_dependency\n", ImportError),
    ("unavailable_renderer = True\n", AttributeError),
    ("raise RuntimeError('unavailable selected renderer')\n", RuntimeError),
    ("unavailable_renderer_name\n", NameError),
    (
        "def global_binstubs(*args, **kwargs):\n"
        "    raise KeyError('fixture renderer input')\n",
        KeyError,
    ),
    ("raise Exception('unavailable selected renderer')\n", Exception),
])
def test_damaged_selected_helper_requires_replacement_but_cannot_be_published(
    selected_application: tuple[Path, Path], helper: str, error: type[Exception],
) -> None:
    slot, _ = selected_application
    root = slot.parent.parent
    before = {path: path.read_bytes() for path in install._expected_frontdoor_contents(slot)}
    (slot / "runtime_application_binstubs.py").write_text(helper, encoding="utf-8")
    assert install.needs_install(slot.name, root)
    with pytest.raises(error):
        install._deploy_binstubs(application_slot=slot)
    assert {path: path.read_bytes() for path in before} == before


def test_renderer_status_does_not_consume_user_interrupts(
    selected_application: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot, _ = selected_application

    def interrupted(_slot: Path) -> dict[Path, str]:
        raise KeyboardInterrupt

    monkeypatch.setattr(install, "_expected_frontdoor_contents", interrupted)
    with pytest.raises(KeyboardInterrupt):
        install._binstubs_are_stale(application_slot=slot)


def test_uncommitted_publication_recovers_neutral_and_global_outputs(
    application: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot, global_bin = application
    root = slot.parent.parent
    payload = tmp_path / "payload"
    references = payload / "references"
    references.mkdir(parents=True)
    (references / "control-plane-provider.json").write_text(
        '{"provider":"fixture-manager"}', encoding="utf-8",
    )
    monkeypatch.setattr(install, "control_plane_providers_dir", lambda: tmp_path / "providers")
    installer: Any = install._runtime_installer()

    def activate(_root: Path, _version: str, **options: Any) -> None:
        options["before_publish"]()

    def fail(_slot: Path) -> None:
        raise RuntimeError("fixture activation failed")

    monkeypatch.setattr(installer, "activate", activate)
    install._deploy_binstubs(application_slot=slot)
    outputs = install._expected_frontdoor_contents(slot)
    for path in outputs:
        path.write_bytes(b"previous " + path.name.encode())
    before = {path: path.read_bytes() for path in outputs}
    with pytest.raises(RuntimeError, match="fixture activation failed"):
        install._complete_slot(
            slot, payload, "1.2.3", root, previous=None, was_current=False,
            reused=False, after_activate=fail,
        )
    assert {path: path.read_bytes() for path in outputs} == before
    assert (global_bin / "worktree-manager-install.cmd").read_bytes().startswith(b"previous")
    assert not (tmp_path / "providers" / "fixture-manager.json").exists()


@pytest.mark.parametrize("command", ["worktree-manager-install", "setup"])
def test_native_neutral_command_tracks_selection_and_forwards_arguments_and_exit(
    application: tuple[Path, Path], command: str,
) -> None:
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    if powershell is None:
        pytest.skip("native PowerShell is unavailable")
    slot, _ = application
    root = slot.parent.parent
    for version in ("1.2.3", "1.2.4"):
        selected = root / "versions" / version
        directory = selected / "bin" if command == "setup" else selected
        directory.mkdir(parents=True, exist_ok=True)
        (directory / (command + ".ps1")).write_text(
            f"Write-Output '{version}'\n"
            "ConvertTo-Json -Compress -InputObject @($args)\n"
            "exit 7\n", encoding="utf-8",
        )
    install._deploy_binstubs(application_slot=slot)
    for version in ("1.2.3", "1.2.4"):
        (root / "current-version").write_text(version + "\n", encoding="utf-8")
        result = subprocess.run(
            [powershell, "-NoLogo", "-NoProfile", "-File", str(root / "bin" / (command + ".ps1")),
             "--stage", "two words"],
            capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert result.returncode == 7, result.stderr
        selected_version, arguments = result.stdout.strip().splitlines()
        assert selected_version == version
        assert json.loads(arguments) == ["--stage", "two words"]
