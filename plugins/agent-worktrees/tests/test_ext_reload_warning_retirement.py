"""Retirement guards for the obsolete extension-reload startup warning."""

from __future__ import annotations

import json
import platform
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import installer


PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN.parents[1]))
from tools import preview_release
import accumulate_bumps
import changefile

RETIRED_ASSETS = (
    "session-ext-reload.ps1",
    "session-ext-reload.sh",
    "ext-reload-hang.md",
)
_WRAPPER_MANIFEST = "launch-wrapper-assets.json"


def _warning_file(proj_dir: Path) -> Path:
    return proj_dir / ".github" / "instructions" / "ext-reload-hang.instructions.md"


def _write_wrapper_manifest(repo: Path, files: tuple[str, ...]) -> None:
    plugin = repo / "plugins" / "agent-worktrees"
    plugin.mkdir(parents=True, exist_ok=True)
    (plugin / _WRAPPER_MANIFEST).write_text(
        json.dumps(
            {
                "schema": "copilot-extensions.launch-wrapper-assets",
                "version": 1,
                "canonicalDir": "worktree-manager/bin",
                "files": list(files),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def test_warning_payload_and_hook_are_removed() -> None:
    scripts = PLUGIN / "scripts"
    for name in RETIRED_ASSETS:
        assert not (scripts / name).exists()

    hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))
    assert "session-ext-reload" not in json.dumps(hooks)

    assert not (scripts / "emit_session_context.py").exists()


def test_installer_retires_previously_deployed_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    assets = repo / "plugins" / "agent-worktrees" / "bin"
    assets.mkdir(parents=True)
    wrapper_files = (
        "launch-session.cmd",
        "launch-session.ps1",
        "pane-wrapper.ps1",
        "psmux-path.ps1",
        "psmux-passthrough.conf",
        "session-options.ps1",
    )
    _write_wrapper_manifest(repo, wrapper_files)
    for name in wrapper_files:
        (assets / name).write_text("wrapper\n", encoding="utf-8")

    install = tmp_path / "install"
    deployed = install / "bin"
    deployed.mkdir(parents=True)
    for name in RETIRED_ASSETS:
        (deployed / name).write_text("stale\n", encoding="utf-8")

    monkeypatch.setattr(installer, "install_dir", lambda: install)
    monkeypatch.setattr(platform, "system", lambda: "Windows")

    assert installer.deploy_wrappers(repo)
    for name in RETIRED_ASSETS:
        assert not (deployed / name).exists()


def test_locked_retired_asset_warns_without_failing_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    assets = repo / "plugins" / "agent-worktrees" / "bin"
    assets.mkdir(parents=True)
    wrapper_files = (
        "launch-session.cmd",
        "launch-session.ps1",
        "pane-wrapper.ps1",
        "psmux-path.ps1",
        "psmux-passthrough.conf",
        "session-options.ps1",
    )
    _write_wrapper_manifest(repo, wrapper_files)
    for name in wrapper_files:
        (assets / name).write_text("wrapper\n", encoding="utf-8")

    install = tmp_path / "install"
    deployed = install / "bin"
    deployed.mkdir(parents=True)
    locked = deployed / RETIRED_ASSETS[0]
    locked.write_text("stale\n", encoding="utf-8")

    original_unlink = Path.unlink

    def unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == locked:
            raise PermissionError("temporarily locked")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(installer, "install_dir", lambda: install)
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(Path, "unlink", unlink)

    assert installer.deploy_wrappers(repo)
    assert locked.exists()
    assert "Could not retire obsolete" in capsys.readouterr().out


@pytest.mark.parametrize("system", ["Linux", "Windows"])
def test_packaged_preview_deploy_wrappers_uses_only_packaged_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str,
) -> None:
    source_root = tmp_path / "source"
    source_plugins = source_root / "plugins"
    source_plugin = source_plugins / "agent-worktrees"
    source_plugin.mkdir(parents=True)
    for name in ("plugin.json", _WRAPPER_MANIFEST):
        shutil.copy2(PLUGIN / name, source_plugin / name)
    wrappers = json.loads((source_plugin / _WRAPPER_MANIFEST).read_text("utf-8"))
    canonical_bin = source_root / "worktree-manager" / "bin"
    canonical_bin.mkdir(parents=True)
    for name in wrappers["files"]:
        shutil.copy2(PLUGIN.parents[1] / "worktree-manager" / "bin" / name, canonical_bin / name)

    monkeypatch.setattr(preview_release, "REPO", source_root)
    monkeypatch.setattr(preview_release, "PLUGINS_DIR", source_plugins)
    monkeypatch.setattr(accumulate_bumps, "PLUGINS_DIR", source_plugins)
    monkeypatch.setattr(changefile, "CHANGEFILES_DIR", source_root / ".changefiles")
    preview = preview_release.build("agent-worktrees", tmp_path / "work")
    for name in wrappers["files"]:
        assert (preview / "bin" / name).read_bytes() == (
            PLUGIN.parents[1] / "worktree-manager" / "bin" / name
        ).read_bytes()
    packaged_root = tmp_path / "packaged-root"
    packaged_plugin = packaged_root / "plugins" / "agent-worktrees"
    packaged_plugin.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(preview, packaged_plugin)

    install = tmp_path / "install"
    monkeypatch.setattr(installer, "install_dir", lambda: install)
    monkeypatch.setattr(platform, "system", lambda: system)

    assert not (packaged_root / "worktree-manager").exists()
    assert installer.deploy_wrappers(packaged_root)
    for name in ("launch-session.sh", "pane-wrapper.sh", "session-options.sh"):
        assert (install / "bin" / name).exists()
    if system == "Windows":
        from agent_worktrees import manager_launch_cli, sessions

        launcher = install / "bin" / "pane-launch.ps1"
        assert launcher.read_bytes() == (
            PLUGIN.parents[1] / "worktree-manager" / "bin" / launcher.name
        ).read_bytes()
        monkeypatch.setattr(
            manager_launch_cli, "_usable_worktree_manager_launcher_dir", lambda: None,
        )
        monkeypatch.setattr(sessions, "_LEGACY_BIN_DIR", str(install / "bin"))
        argv = sessions._mux_pane_cmd("id", ["program", ""], is_tmux=False)
        try:
            assert argv[-3] == "'" + str(launcher).replace("'", "''") + "'"
            manifest = Path(argv[-1][1:-1].replace("''", "'"))
            assert json.loads(manifest.read_text("utf-8"))["argv"] == [
                "-AwWt", "id", "program", "",
            ]
        finally:
            sessions.cleanup_mux_pane_args(argv)


def test_live_checkout_deploy_wrappers_falls_back_to_canonical_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    plugin = repo / "plugins" / "agent-worktrees"
    plugin.mkdir(parents=True, exist_ok=True)
    _write_wrapper_manifest(repo, ("launch-session.sh", "pane-wrapper.sh", "session-options.sh"))
    canonical = repo / "worktree-manager" / "bin"
    canonical.mkdir(parents=True)
    for name, content in {
        "launch-session.sh": "#!/usr/bin/env bash\n",
        "pane-wrapper.sh": "#!/usr/bin/env bash\n",
        "session-options.sh": "session opts\n",
    }.items():
        (canonical / name).write_text(content, encoding="utf-8")

    install = tmp_path / "install"
    monkeypatch.setattr(installer, "install_dir", lambda: install)
    monkeypatch.setattr(platform, "system", lambda: "Linux")

    assert not (plugin / "bin").exists()
    assert installer.deploy_wrappers(repo)
    for name in ("launch-session.sh", "pane-wrapper.sh", "session-options.sh"):
        assert (install / "bin" / name).exists()


def test_remove_managed_instruction_retires_marked(tmp_path: Path) -> None:
    proj = tmp_path / ".proj"
    path = _warning_file(proj)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{m._INSTRUCTION_MARKER}\n# stale managed warning\n")

    m._remove_managed_instruction(proj, "ext-reload-hang.instructions.md")
    assert not path.exists()


def test_remove_managed_instruction_leaves_unmarked_user_file(
    tmp_path: Path,
) -> None:
    proj = tmp_path / ".proj"
    path = _warning_file(proj)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# user's own instructions, not ours\n")

    m._remove_managed_instruction(proj, "ext-reload-hang.instructions.md")
    assert path.exists()


def test_cleanup_still_sweeps_stale_warning(tmp_path: Path) -> None:
    proj = tmp_path / ".proj"
    path = _warning_file(proj)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{m._INSTRUCTION_MARKER}\n# stale\n")

    m._cleanup_stale_instructions(proj)
    assert not path.exists()
