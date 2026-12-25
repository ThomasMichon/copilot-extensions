"""Verify Docker admission, isolation arguments and unknown-outcome cleanup."""

from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_procutil.owned_process import OwnedCleanupError
from agent_pull_requests import attribution_checker_sandbox as sandbox
from agent_pull_requests.attribution_recovery_proof import RecoveryRefusal

_IMAGE = "sha256:" + "d" * 64
_CONTAINER = "e" * 64


@pytest.mark.parametrize("behavior", ["pass", "volumes", "timeout"])
def test_checker_never_mounts_host_state_or_uses_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, behavior: str,
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        if argv[3] == "image":
            line = 'linux {"/data":{}}' if behavior == "volumes" else "linux null"
            return subprocess.CompletedProcess(argv, 0, line, "")
        if argv[3] == "create":
            return subprocess.CompletedProcess(argv, 0, _CONTAINER, "")
        if argv[3] == "rm":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if behavior == "timeout":
            raise subprocess.TimeoutExpired(argv, 30)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(sandbox, "docker_command", lambda root: "/fixture/docker")
    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    monkeypatch.setenv("FIXTURE_SECRET", "synthetic")
    if behavior == "pass":
        assert sandbox.check_isolated(_IMAGE, b"pass", {"action": "edited"}, source_root=tmp_path)
    else:
        with pytest.raises(RecoveryRefusal, match="declared volumes" if behavior == "volumes" else "did not finish"):
            sandbox.check_isolated(_IMAGE, b"pass", {"action": "edited"}, source_root=tmp_path)
    if behavior == "volumes":
        assert len(calls) == 1
        return
    flags, _ = calls[1]
    assert {"--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--log-driver=none", "--no-healthcheck",
            "--user", _IMAGE} <= set(flags)
    assert "--mount" not in flags and "--volume" not in flags
    start, options = calls[2]
    assert start[3:] == ["start", "--attach", "--interactive", _CONTAINER]
    assert "FIXTURE_SECRET" not in options["env"]
    packet = json.loads(options["input_text"])
    assert base64.b64decode(packet["code"]) == b"pass"
    if behavior == "timeout":
        assert calls[3][0][3:] == ["rm", "--force", _CONTAINER]


@pytest.mark.parametrize("stage", ["inspect", "create", "start", "remove"])
def test_owned_cleanup_settles_before_another_docker_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stage: str,
) -> None:
    flow: list[str] = []

    def settle(deadline: float) -> None:
        flow.append("settled")

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmd = argv[3]
        flow.append(cmd)
        if (cmd, stage) in (("image", "inspect"), ("create", "create"), ("start", "start")):
            raise OwnedCleanupError(None, cleanup_retry=settle)
        if cmd == "create":
            return subprocess.CompletedProcess(argv, 0, _CONTAINER, "")
        if cmd == "start":
            raise subprocess.TimeoutExpired(argv, 30)
        if cmd == "rm" and stage == "remove":
            raise OwnedCleanupError(None, cleanup_retry=settle)
        return subprocess.CompletedProcess(argv, 0, "linux null", "")

    monkeypatch.setattr(sandbox, "docker_command", lambda root: "/fixture/docker")
    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    with pytest.raises(RecoveryRefusal):
        sandbox.check_isolated(_IMAGE, b"pass", {}, source_root=tmp_path)
    assert flow == {
        "inspect": ["image", "settled"],
        "create": ["image", "create", "settled"],
        "start": ["image", "create", "start", "settled", "rm"],
        "remove": ["image", "create", "start", "rm", "settled"],
    }[stage]


def test_unretryable_native_cleanup_blocks_removal_without_relaunch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    pending: list[tuple[OwnedCleanupError, str]] = []
    calls: list[str] = []
    error = OwnedCleanupError(None)

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmd = argv[3]
        calls.append(cmd)
        if cmd == "create":
            return subprocess.CompletedProcess(argv, 0, _CONTAINER, "")
        if cmd == "start":
            raise error
        return subprocess.CompletedProcess(argv, 0, "linux null", "")

    monkeypatch.setattr(sandbox, "_PENDING_CLEANUP", pending)
    monkeypatch.setattr(sandbox, "docker_command", lambda root: "/fixture/docker")
    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    with pytest.raises(sandbox.CheckerCleanupPending, match="cleanup remains unconfirmed"):
        sandbox.check_isolated(_IMAGE, b"pass", {}, source_root=tmp_path)
    assert pending == [(error, _CONTAINER)] and calls == ["image", "create", "start"]


def test_docker_selection_excludes_checkout_and_relative_path_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root = tmp_path / "source"
    trusted = tmp_path / "installed"
    root.mkdir()
    trusted.mkdir()
    filename = "docker.exe" if os.name == "nt" else "docker"
    for location in (root, trusted):
        executable = location / filename
        executable.write_bytes(b"fixture")
        executable.chmod(0o700)
    monkeypatch.chdir(root)
    monkeypatch.setenv("PATH", os.pathsep.join((".", str(root), str(trusted))))
    assert Path(sandbox.docker_command(root)) == trusted / filename
