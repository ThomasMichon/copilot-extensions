"""E23 regression tests: pre-E15 Windows \\\\?\\ project binstubs upgrade cleanly."""

from __future__ import annotations

import hashlib
import json
import platform
from pathlib import Path, PureWindowsPath

import pytest

from agent_worktrees import installer as inst
from agent_worktrees import project_command_migration as migration
from agent_worktrees import project_command_templates as templates
from agent_worktrees import registry_paths


def _seed_extended_binstubs(
    bin_dir: Path,
    *,
    project: str,
    payload: Path,
    extended_bin: PureWindowsPath,
    newline: str,
) -> dict[str, str]:
    bin_dir.mkdir(parents=True, exist_ok=True)
    rendered = templates.render(project, payload, windows=True, family="current", user_bin=extended_bin)
    stubs: dict[str, str] = {}
    for filename, text in rendered.items():
        raw = (text.replace("\r\n", "\n") if newline == "\n" else text).encode("utf-8")
        (bin_dir / filename).write_bytes(raw)
        stubs[inst._stub_key(filename)] = hashlib.sha256(raw).hexdigest()
    return stubs


def test_historical_user_bins_handles_drive_and_unc_windows_paths() -> None:
    drive = PureWindowsPath(r"C:\Users\example\.copilot-extensions\apps\agent-worktrees\bin")
    assert migration._historical_user_bins(drive, windows=True) == (
        drive,
        PureWindowsPath(r"\\?\C:\Users\example\.copilot-extensions\apps\agent-worktrees\bin"),
    )
    assert migration._historical_user_bins(drive, windows=False) == (drive,)

    unc = PureWindowsPath(r"\\server\share\apps\agent-worktrees\bin")
    assert migration._historical_user_bins(unc, windows=True) == (
        unc,
        PureWindowsPath(r"\\?\UNC\server\share\apps\agent-worktrees\bin"),
    )
    assert migration._historical_user_bins(None, windows=True) == (None,)
    assert migration._strip_extended_prefix(r"\\?\C:\Users\example\bin") == r"C:\Users\example\bin"
    assert migration._strip_extended_prefix("//?/C:/Users/example/bin") == "C:/Users/example/bin"
    assert migration._strip_extended_prefix(r"\\?\UNC\server\share\bin") == r"\\server\share\bin"


@pytest.mark.parametrize("newline", ["\r\n", "\n"])
@pytest.mark.parametrize("relocating", [False, True])
def test_e23_validate_admits_pre_e15_extended_length_binstubs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    newline: str,
    relocating: bool,
) -> None:
    """Receipted pre-E15 \\\\?\\ binstubs (CRLF or LF) are admitted on both same-slot and relocating upgrades."""
    project = "example-harness"
    runtime = tmp_path / "apps" / "agent-worktrees"
    bin_dir = runtime / "bin"
    old_payload = runtime / "snapshots" / "1.38.0"
    new_payload = tmp_path / "payload" / "agent-worktrees"
    for root, ver in ((old_payload, "1.38.0"), (new_payload, "1.38.1")):
        root.mkdir(parents=True)
        (root / "plugin.json").write_text(
            json.dumps({"name": "agent-worktrees", "version": ver, "repository": "https://example.invalid/suite.git"}),
            encoding="utf-8",
        )
    (runtime / "deploy-manifest.json").write_text(
        json.dumps({"source": {"path": new_payload.as_posix(), "plugin": "agent-worktrees"}}),
        encoding="utf-8",
    )

    plain_win_bin = PureWindowsPath(r"C:\Users\example\.copilot-extensions\apps\agent-worktrees\bin")
    extended_win_bin = PureWindowsPath(r"\\?\C:\Users\example\.copilot-extensions\apps\agent-worktrees\bin")

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(inst, "install_dir", lambda: runtime)
    monkeypatch.setattr(inst, "local_bin", lambda: plain_win_bin)
    monkeypatch.setattr(registry_paths, "installation_context", lambda: None)
    monkeypatch.setattr(
        inst,
        "_project_binstub_specs",
        lambda name, **_kw: [
            (bin_dir / filename, text)
            for filename, text in templates.render(
                name, new_payload, windows=True, family="current", user_bin=plain_win_bin,
            ).items()
        ],
    )

    owner = {
        "plugin": "agent-worktrees",
        "plugin_version": "1.38.1",
        "payload_root": new_payload.as_posix(),
        "marketplace": "local",
        "repository": "https://example.invalid/suite.git",
    }
    receipt_owner = (
        {**owner, "plugin_version": "1.38.0", "payload_root": old_payload.as_posix()}
        if relocating
        else dict(owner)
    )
    stubs = _seed_extended_binstubs(
        bin_dir,
        project=project,
        payload=old_payload if relocating else new_payload,
        extended_bin=extended_win_bin,
        newline=newline,
    )
    identity = {
        "name": inst._stub_key(project),
        "path": str(tmp_path / "repo"),
        "remote": "https://example.invalid/harness.git",
    }
    receipt = {
        "owner": receipt_owner,
        "runtime": {"root": str(runtime)},
        "project": dict(identity),
        "stubs": stubs,
    }

    admission = migration.validate(project, receipt, owner, identity)
    assert admission.historical is True
    assert set(admission.stubs) == {inst._stub_key(f"{project}.ps1"), inst._stub_key(f"{project}.cmd")}


def test_e23_validate_still_rejects_unreceipted_or_modified_extended_binstubs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E23 admission never weakens receipt or content-integrity guarantees."""
    project = "example-harness"
    runtime = tmp_path / "apps" / "agent-worktrees"
    bin_dir = runtime / "bin"
    payload = tmp_path / "payload" / "agent-worktrees"
    payload.mkdir(parents=True)
    plain_win_bin = PureWindowsPath(r"C:\Users\example\.copilot-extensions\apps\agent-worktrees\bin")
    extended_win_bin = PureWindowsPath(r"\\?\C:\Users\example\.copilot-extensions\apps\agent-worktrees\bin")

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(inst, "install_dir", lambda: runtime)
    monkeypatch.setattr(inst, "local_bin", lambda: plain_win_bin)
    monkeypatch.setattr(registry_paths, "installation_context", lambda: None)
    monkeypatch.setattr(
        inst,
        "_project_binstub_specs",
        lambda name, **_kw: [
            (bin_dir / filename, text)
            for filename, text in templates.render(
                name, payload, windows=True, family="current", user_bin=plain_win_bin,
            ).items()
        ],
    )
    owner = {
        "plugin": "agent-worktrees",
        "plugin_version": "1.38.1",
        "payload_root": payload.as_posix(),
        "marketplace": "local",
        "repository": "https://example.invalid/suite.git",
    }
    stubs = _seed_extended_binstubs(
        bin_dir, project=project, payload=payload, extended_bin=extended_win_bin, newline="\r\n",
    )
    identity = {
        "name": inst._stub_key(project),
        "path": str(tmp_path / "repo"),
        "remote": "https://example.invalid/harness.git",
    }
    # 1. Unreceipted extended shortcut must still fail closed.
    with pytest.raises(inst.BinstubContentError, match="unreceipted"):
        migration.validate(project, None, owner, identity)

    # 2. Tampered extended shortcut (even if receipted to the tampered hash) must still fail closed.
    tampered = (bin_dir / f"{project}.ps1").read_bytes() + b"\r\n# user edit\r\n"
    (bin_dir / f"{project}.ps1").write_bytes(tampered)
    stubs[inst._stub_key(f"{project}.ps1")] = hashlib.sha256(tampered).hexdigest()
    receipt = {"owner": dict(owner), "runtime": {"root": str(runtime)}, "project": dict(identity), "stubs": stubs}
    with pytest.raises(inst.BinstubContentError, match="refusing unknown generated bytes"):
        migration.validate(project, receipt, owner, identity)
