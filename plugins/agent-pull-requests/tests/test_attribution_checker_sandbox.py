"""Verify Docker admission, isolation arguments and unknown-outcome cleanup."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
from typing import Any

import pytest

from agent_procutil.owned_process import OwnedCleanupError
from agent_pull_requests import attribution_checker_sandbox as sandbox
from agent_pull_requests.attribution_recovery_proof import RecoveryRefusal

_IMAGE = "sha256:" + "d" * 64


@pytest.mark.parametrize("behavior", ["pass", "volumes", "timeout"])
def test_checker_never_mounts_host_state_or_uses_network(
    monkeypatch: pytest.MonkeyPatch, behavior: str,
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        if argv[3] == "image":
            line = 'linux {"/data":{}}' if behavior == "volumes" else "linux null"
            return subprocess.CompletedProcess(argv, 0, line, "")
        if argv[3] == "rm":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if behavior == "timeout":
            raise subprocess.TimeoutExpired(argv, 30)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(shutil, "which", lambda name: "/fixture/docker")
    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    monkeypatch.setenv("FIXTURE_SECRET", "synthetic")
    if behavior == "pass":
        assert sandbox.check_isolated(_IMAGE, b"pass", {"action": "edited"})
    else:
        with pytest.raises(RecoveryRefusal, match="declared volumes" if behavior == "volumes" else "did not finish"):
            sandbox.check_isolated(_IMAGE, b"pass", {"action": "edited"})
    if behavior == "volumes":
        assert len(calls) == 1
        return
    flags, options = calls[1]
    assert {"--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--log-driver=none", "--no-healthcheck",
            "--user", _IMAGE} <= set(flags)
    assert "--mount" not in flags and "--volume" not in flags
    assert "FIXTURE_SECRET" not in options["env"]
    packet = json.loads(options["input_text"])
    assert base64.b64decode(packet["code"]) == b"pass"
    if behavior == "timeout":
        assert calls[2][0][3:] == ["rm", "--force", flags[flags.index("--name") + 1]]


@pytest.mark.parametrize("stage", ["inspect", "run", "remove"])
def test_owned_cleanup_settles_before_another_docker_call(
    monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    flow: list[str] = []

    def settle(deadline: float) -> None:
        flow.append("settled")

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmd = argv[3]
        flow.append(cmd)
        if cmd == "image" and stage == "inspect" or cmd == "run" and stage == "run":
            raise OwnedCleanupError(None, cleanup_retry=settle)
        if cmd == "run":
            raise subprocess.TimeoutExpired(argv, 30)
        if cmd == "rm" and stage == "remove":
            raise OwnedCleanupError(None, cleanup_retry=settle)
        return subprocess.CompletedProcess(argv, 0, "linux null", "")

    monkeypatch.setattr(shutil, "which", lambda name: "/fixture/docker")
    monkeypatch.setattr(sandbox, "run_caller_owned", run)
    with pytest.raises(RecoveryRefusal):
        sandbox.check_isolated(_IMAGE, b"pass", {})
    assert flow == {
        "inspect": ["image", "settled"],
        "run": ["image", "run", "settled", "rm"],
        "remove": ["image", "run", "rm", "settled"],
    }[stage]
