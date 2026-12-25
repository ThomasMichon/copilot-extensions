"""The optional absence fallback cannot outlive or escape its caller budget."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest
from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned

from worktree_manager import automatic_updates_absence as absence
from worktree_manager import automatic_updates_process as process, runtime_identity
from worktree_manager.automatic_updates_policy import PolicyError


@pytest.fixture
def supported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(absence, "sys", SimpleNamespace(platform="linux", executable=sys.executable))
    monkeypatch.setattr(runtime_identity, "running_slot", lambda: None)
    monkeypatch.setattr(process, "update_environment", lambda root: {"EXAMPLE": "scrubbed"})
    return {
        "contract": 1, "execution_source": str(Path(absence.__file__).resolve()),
        "blockers": [],
    }


@pytest.mark.parametrize("retained_slot", [False, True])
def test_one_finite_observation_uses_the_executing_runtime_and_scrubbed_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, supported: dict[str, Any],
    retained_slot: bool,
) -> None:
    slot = tmp_path / "versions/example" if retained_slot else None
    monkeypatch.setattr(runtime_identity, "running_slot", lambda: slot)
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert argv[0] == sys.executable and "-I" in argv and "-B" in argv
        assert argv[-4:] == ["--home", str(tmp_path), "--config", str(tmp_path / "config")]
        if slot is not None:
            assert str(slot / ".runtime-bootstrap/runtime_launcher.py") in argv
            assert "-S" in argv
        assert kwargs["env"] == {"EXAMPLE": "scrubbed"}
        assert kwargs["timeout"] == 10 and kwargs["budget"].cleanup_reserve == 2
        assert kwargs["max_stdout_bytes"] == kwargs["max_stderr_bytes"] == 65536
        return subprocess.CompletedProcess(argv, 0, json.dumps(supported), "")

    monkeypatch.setattr(absence, "run_caller_owned", run)
    assert absence.read_linux_absence(tmp_path, tmp_path / "config") == []
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["nonzero", "invalid", "other-source"])
def test_failed_or_wrong_generation_observation_is_not_replayed_or_assumed_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, supported: dict[str, Any], failure: str,
) -> None:
    calls = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        payload = {**supported, "execution_source": "another generation"}
        return subprocess.CompletedProcess(
            argv, 2 if failure == "nonzero" else 0,
            "{" if failure == "invalid" else json.dumps(payload),
            "observation unconfirmed",
        )

    monkeypatch.setattr(absence, "run_caller_owned", run)
    with pytest.raises(PolicyError):
        absence.read_linux_absence(tmp_path, tmp_path / "config")
    assert len(calls) == 1


def test_unconfirmed_cleanup_retains_the_original_exception_and_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, supported: dict[str, Any],
) -> None:
    pending = OwnedCleanupError(None)
    calls = []

    def run(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        raise pending

    monkeypatch.setattr(absence, "run_caller_owned", run)
    with pytest.raises(OwnedCleanupError) as raised:
        absence.read_linux_absence(tmp_path, tmp_path / "config")
    assert raised.value is pending and len(calls) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="native contained Linux process lifetime")
def test_blocking_observer_construction_cannot_outlive_the_actual_caller_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, supported: dict[str, Any],
) -> None:
    output: list[str] = []
    program = (
        "import os,time; from pathlib import Path; p=os.getpid(); "
        "s=Path('/proc/'+str(p)+'/stat').read_text(); "
        "print(str(p)+':'+s[s.rfind(')')+2:].split()[19],flush=True); time.sleep(60)"
    )

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        try:
            result = run_caller_owned([sys.executable, "-c", program], **kwargs)
        except subprocess.TimeoutExpired as exc:
            raw = exc.stdout or ""
            output.append(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            raise
        output.append(str(result.stdout))
        return result

    monkeypatch.setattr(absence, "_OBSERVATION_TIMEOUT", 2.0)
    monkeypatch.setattr(absence, "run_caller_owned", run)
    started = time.monotonic()
    with pytest.raises(PolicyError, match="failed or is unconfirmed"):
        absence.read_linux_absence(tmp_path, tmp_path / "config")
    assert time.monotonic() - started < 5
    pid, birth = output[0].strip().splitlines()[0].split(":")
    record = Path("/proc") / pid / "stat"
    try:
        current = record.read_text()
    except FileNotFoundError:
        pass
    else:
        assert current[current.rfind(")") + 2:].split()[19] != birth
