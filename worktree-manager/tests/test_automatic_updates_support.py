"""Startup support is negotiated with the immutable installed Manager selection."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest
from agent_procutil.owned_process import OwnedCleanupError

from worktree_manager import automatic_updates_observation_cli as observation
from worktree_manager import automatic_updates_support as support
from worktree_manager.automatic_updates_policy import PolicyError


@pytest.fixture
def selection(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    command = ["selected-python", "retained-launcher", "-m", "worktree_manager",
               "automatic-updates", "capabilities", "--json"]
    monkeypatch.setattr(support, "selected_command", lambda root, args: list(command))
    monkeypatch.setattr(support, "update_environment", lambda root: {"selected-root": str(root)})
    return command


def test_actual_provider_json_roundtrip_and_owned_process_budget(
    selection: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(observation, "sys", SimpleNamespace(platform="win32"))
    payload = {**observation.capabilities(), "future": {"ignored": True}}
    calls = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    monkeypatch.setattr(support, "run_caller_owned", run)
    assert support.require_windows_worker(tmp_path) == selection
    assert len(calls) == 1
    argv, options = calls[0]
    assert argv == selection
    assert options["timeout"] == 60
    assert options["max_stdout_bytes"] == options["max_stderr_bytes"] == 65536
    assert options["env"] == {"selected-root": str(tmp_path)}
    assert options["budget"].cleanup_reserve == 2


@pytest.mark.parametrize("payload", [
    "{", "[]",
    ('{"schema":"copilot-extensions.automatic-update-observation","version":1,"version":1,'
     '"capabilities":["windows-automatic-worker-receiver-v1"]}'),
    json.dumps({"schema": observation.SCHEMA, "version": True,
                "capabilities": [observation.WORKER_CAPABILITY]}),
    json.dumps({"schema": observation.SCHEMA, "version": 2,
                "capabilities": [observation.WORKER_CAPABILITY]}),
    json.dumps({"schema": observation.SCHEMA, "version": 1,
                "capabilities": ["ownership-v1"]}),
    json.dumps({"schema": observation.SCHEMA, "version": 1,
                "capabilities": [observation.WORKER_CAPABILITY, 1]}),
])
def test_invalid_or_older_provider_does_not_gain_startup_support(
    selection: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: str,
) -> None:
    monkeypatch.setattr(
        support, "run_caller_owned",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, payload, ""),
    )
    with pytest.raises(PolicyError):
        support.require_windows_worker(tmp_path)
    assert not list(tmp_path.iterdir())


def test_changed_selection_refuses_without_fallback(
    selection: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        selection[0] = "replacement-python"
        payload = {
            "schema": observation.SCHEMA, "version": 1,
            "capabilities": [observation.WORKER_CAPABILITY],
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    monkeypatch.setattr(support, "run_caller_owned", run)
    with pytest.raises(PolicyError, match="changed"):
        support.require_windows_worker(tmp_path)
    assert len(calls) == 1


@pytest.mark.parametrize("mode", ["nonzero", "timeout", "cleanup"])
def test_failed_observation_never_replays_or_loses_cleanup_custody(
    selection: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    pending = OwnedCleanupError(None)
    calls = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if mode == "cleanup":
            raise pending
        if mode == "timeout":
            raise subprocess.TimeoutExpired(argv, 60)
        return subprocess.CompletedProcess(argv, 2, "", "unsupported command")

    monkeypatch.setattr(support, "run_caller_owned", run)
    if mode == "cleanup":
        with pytest.raises(OwnedCleanupError) as raised:
            support.require_windows_worker(tmp_path)
        assert raised.value is pending
    else:
        with pytest.raises(PolicyError):
            support.require_windows_worker(tmp_path)
    assert len(calls) == 1
