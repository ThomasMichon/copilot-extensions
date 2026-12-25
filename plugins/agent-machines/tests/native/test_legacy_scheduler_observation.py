"""Opt-in native observations and private kernel controls, never an updater."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable

import pytest
from agent_procutil import no_window_kwargs

from agent_machines import fleet_update_state, self_update_state
from agent_machines import fleet_update_lock, self_update_lock, self_update_tasks
from agent_machines.scheduler_retirement import (
    RetirementBusy,
    live_tier_lock_owner,
    run_windows_scheduler_command,
    windows_mutation_guard_script,
    windows_mutation_script,
)
from agent_machines.self_update_types import CommandResult, default_command_runner
from agent_machines.windows_scheduler_query import _ps_literal, windows_scheduler_observation_script

pytestmark = [
    pytest.mark.portfolio_tier("T3"),
    pytest.mark.effect("host-state"),
    pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
    pytest.mark.contract("agent_machines.legacy_scheduler_observation"),
    pytest.mark.skipif(
        sys.platform != "win32"
        or os.environ.get("AGENT_MACHINES_NATIVE_SCHEDULER_OBSERVATION") != "1",
        reason="explicit native scheduler observation acceptance required",
    ),
]


def native_command(host: str, script: str, *, mutation: bool = False) -> CommandResult:
    binary = shutil.which(host)
    assert binary is not None, f"qualified shell host is unavailable: {host}"
    outcome = run_windows_scheduler_command(
        [binary, "-NoProfile", "-NonInteractive", "-Command", script],
        runner=default_command_runner, timeout=20, mutation=mutation,
    )
    return CommandResult(
        list(outcome.argv), outcome.returncode, outcome.stdout, outcome.stderr,
    )


@pytest.mark.parametrize("host", ["powershell", "pwsh"])
def test_native_absent_root_task_retains_addressed_identity(
    host: str, record_property: Callable[[str, object], None],
) -> None:
    binary = shutil.which(host)
    assert binary is not None, f"qualified shell host is unavailable: {host}"
    name = "ce-scheduler-absence-fixture-" + uuid.uuid4().hex
    script = windows_scheduler_observation_script(name)
    started = time.perf_counter()
    result = subprocess.run(
        [binary, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, encoding="utf-8", timeout=20, **no_window_kwargs(),
    )
    elapsed = time.perf_counter() - started
    assert result.returncode == 0, (result.stdout, result.stderr)
    payload = json.loads(result.stdout)
    assert payload["present"] is False
    assert payload["task_name"] == name and payload["task_path"] == "\\"
    assert isinstance(payload["observed_user"], str) and payload["observed_user"].strip()
    record_property("native_absence_seconds", elapsed)
    record_property("shell_host", host)


@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_native_recorded_lock_observation_preserves_fixture_and_reports_cost(
    tmp_path: Path, kind: str, record_property: Callable[[str, object], None],
) -> None:
    state = self_update_state if kind == "self" else fleet_update_state
    path = state.lock_path("sweep", tmp_path)
    path.parent.mkdir(parents=True)
    contents = json.dumps({"pid": os.getpid()}).encode("utf-8")
    path.write_bytes(contents)
    before = path.stat()
    samples = []
    for _ in range(20):
        started = time.perf_counter()
        assert live_tier_lock_owner(kind, "sweep", tmp_path) == os.getpid()
        samples.append(time.perf_counter() - started)
    after = path.stat()
    assert path.read_bytes() == contents
    assert (before.st_ino, before.st_size, before.st_mtime_ns) == (
        after.st_ino, after.st_size, after.st_mtime_ns,
    )
    record_property("native_lock_observation_seconds", json.dumps(samples))
    record_property("observed_lock_kind", kind)


@pytest.mark.parametrize("host", ["powershell", "pwsh"])
@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_native_updater_mutex_and_powershell_guard_share_one_private_kernel_object(
    monkeypatch: pytest.MonkeyPatch, host: str, kind: str,
    record_property: Callable[[str, object], None],
) -> None:
    state = self_update_state if kind == "self" else fleet_update_state
    locks = self_update_lock if kind == "self" else fleet_update_lock
    name = "Global\\ce-scheduler-qualification-" + uuid.uuid4().hex
    monkeypatch.setattr(state, "mutex_name", lambda tier: name)
    mutex = locks._WindowsMutex(name)
    script = windows_mutation_script(kind, "sweep", "Write-Output 'private-body-executed'")
    try:
        assert mutex.try_acquire() == "acquired"
        with pytest.raises(RetirementBusy):
            native_command(host, script, mutation=True)
        mutex.release()
        outcome = native_command(host, script, mutation=True)
        assert outcome.returncode == 0, outcome.output
        assert outcome.stdout.splitlines() == ["private-body-executed"]
        # Retaining this handle makes abandoned ownership distinguishable from release.
        assert mutex.try_acquire() == "acquired"
        record_property("native_mutex_contended_then_released", True)
        record_property("shell_host", host)
        record_property("observed_lock_kind", kind)
    finally:
        mutex.release()
        mutex.close()


@pytest.mark.parametrize("host", ["powershell", "pwsh"])
def test_native_guard_holds_file_sharing_through_body_and_releases_before_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str,
    record_property: Callable[[str, object], None],
) -> None:
    binary = shutil.which(host)
    assert binary is not None, f"qualified shell host is unavailable: {host}"
    name = "ce-scheduler-absence-fixture-" + uuid.uuid4().hex
    spec = replace(self_update_state.TIER_SPECS["sweep"], task_name=name)
    monkeypatch.setitem(self_update_state.TIER_SPECS, "sweep", spec)
    mutex_name = "Global\\ce-scheduler-qualification-" + uuid.uuid4().hex
    monkeypatch.setattr(self_update_state, "mutex_name", lambda tier: mutex_name)
    observed = native_command(host, windows_scheduler_observation_script(name))
    assert observed.returncode == 0, observed.output
    snapshot = self_update_tasks._snapshot_from_payload(
        "sweep", json.loads(observed.stdout), home=tmp_path,
    )
    assert snapshot.present is False
    with subprocess.Popen(
        [binary, "-NoProfile", "-NonInteractive", "-Command", "exit 0"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", **no_window_kwargs(),
    ) as exited:
        try:
            exited.communicate(timeout=10)
            assert exited.returncode == 0
            path = self_update_state.lock_path("sweep", tmp_path)
            path.parent.mkdir(parents=True)
            contents = json.dumps({"pid": exited.pid}).encode("utf-8")
            path.write_bytes(contents)
            guard = windows_mutation_guard_script(
                "self", self_update_tasks, "sweep", snapshot, home=tmp_path,
            )
            attempt = f"""
$writer = [IO.File]::Open({_ps_literal(str(path))},
  [IO.FileMode]::Open, [IO.FileAccess]::Write, [IO.FileShare]::None)
$writer.Dispose()
""".strip()
            body = guard + "\n" + f"""
$blocked = $false
try {{
  {attempt}
}} catch [IO.IOException] {{
  if (($_.Exception.GetBaseException().HResult -band 65535) -ne 32) {{ throw }}
  $blocked = $true
}}
if (-not $blocked) {{ throw 'guard did not retain the private file sharing boundary' }}
Write-Output 'private-write-blocked'
""".strip()
            script = "& {\n" + windows_mutation_script("self", "sweep", body) + "\n}\n"
            script += attempt + "\nWrite-Output 'private-file-released'"
            outcome = native_command(host, script, mutation=True)
            assert outcome.returncode == 0, outcome.output
            assert outcome.stdout.splitlines() == ["private-write-blocked", "private-file-released"]
            assert path.read_bytes() == contents
            record_property("native_file_sharing_held_then_released", True)
            record_property("shell_host", host)
        finally:
            if exited.poll() is None:
                exited.kill()
                exited.wait(timeout=10)
