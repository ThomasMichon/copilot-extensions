"""Tests for Windows Dev Drive storage advisories in agent-machines."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agent_machines import __main__ as cli, storage_advice


def test_non_windows_emits_no_storage_advisories() -> None:
    assert storage_advice.inspect_windows_storage(
        platform="linux",
        filesystem_probe=lambda _path: "NTFS",
    ) == []


def test_windows_ntfs_emits_both_dev_drive_advisories(tmp_path: Path) -> None:
    advisories = storage_advice.inspect_windows_storage(
        platform="win32",
        env={"LOCALAPPDATA": str(tmp_path / "Local")},
        home=tmp_path,
        filesystem_probe=lambda _path: "NTFS",
    )
    codes = [item["code"] for item in advisories]
    assert codes == ["copilot-home-not-dev-drive", "copilot-cache-not-dev-drive"]
    assert advisories[0]["env_var"] == "COPILOT_HOME"
    assert advisories[0]["filesystem"] == "NTFS"
    assert advisories[1]["env_var"] == "COPILOT_CACHE_HOME"


def test_windows_refs_volume_clears_advisories(tmp_path: Path) -> None:
    dev_home = tmp_path / "dev-copilot"
    ntfs_cache = tmp_path / "ntfs-cache"
    dev_home.mkdir()
    ntfs_cache.mkdir()

    def probe(path: Path) -> str:
        return "ReFS" if path == dev_home else "NTFS"

    advisories = storage_advice.inspect_windows_storage(
        platform="win32",
        env={"COPILOT_HOME": str(dev_home), "COPILOT_CACHE_HOME": str(ntfs_cache)},
        home=tmp_path,
        filesystem_probe=probe,
    )
    assert [item["code"] for item in advisories] == ["copilot-cache-not-dev-drive"]

    both_refs = storage_advice.inspect_windows_storage(
        platform="win32",
        env={"COPILOT_HOME": str(dev_home), "COPILOT_CACHE_HOME": str(ntfs_cache)},
        home=tmp_path,
        filesystem_probe=lambda _path: "ReFS",
    )
    assert both_refs == []


def test_doctor_json_includes_storage_advisories_without_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        storage_advice,
        "inspect_windows_storage",
        lambda: [{
            "code": "copilot-home-not-dev-drive",
            "env_var": "COPILOT_HOME",
            "path": str(tmp_path / ".copilot"),
            "filesystem": "NTFS",
            "message": "move COPILOT_HOME to a Dev Drive",
        }],
    )
    rc = cli.main(["doctor", "--machine", "box-1", "--repo", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["storage_advisories"][0]["code"] == "copilot-home-not-dev-drive"


def test_volume_filesystem_uses_mounted_volume_root_not_drive_anchor(tmp_path: Path) -> None:
    """A Dev Drive mounted at a folder (e.g. C:\\DevDrive) resolves its mount root, not C:\\."""
    mounted = tmp_path / "DevDrive" / "copilot"
    mounted.mkdir(parents=True)
    probed_roots: list[str] = []

    def fake_mount(target: str) -> str:
        assert target == str(mounted.resolve())
        return str((tmp_path / "DevDrive").resolve())

    def fake_info(root: str) -> str:
        probed_roots.append(root)
        return "ReFS" if "DevDrive" in root else "NTFS"

    fs = storage_advice.volume_filesystem(
        mounted / "session-state",
        volume_path_name=fake_mount,
        volume_info=fake_info,
    )
    assert fs == "ReFS"
    assert len(probed_roots) == 1
    assert probed_roots[0].endswith(("DevDrive\\", "DevDrive/"))


def test_volume_filesystem_resolves_junction_or_symlink_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A directory junction or symlink targeting another volume probes the target's volume."""
    link_path = tmp_path / "home" / ".copilot"
    link_path.parent.mkdir(parents=True)
    link_path.mkdir()
    real_target = tmp_path / "dev-drive-target"
    real_target.mkdir()
    seen_targets: list[str] = []

    monkeypatch.setattr(
        os.path,
        "realpath",
        lambda p: str(real_target) if Path(p) == link_path else str(p),
    )

    def fake_mount(target: str) -> str:
        seen_targets.append(target)
        return str(real_target)

    fs = storage_advice.volume_filesystem(
        link_path / "session-state",
        volume_path_name=fake_mount,
        volume_info=lambda root: "ReFS" if str(real_target) in root else "NTFS",
    )
    assert fs == "ReFS"
    assert seen_targets == [str(real_target)]

