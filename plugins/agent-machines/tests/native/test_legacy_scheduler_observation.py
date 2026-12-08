"""Opt-in native observations; never register a task or run an updater."""

from __future__ import annotations

import json
import os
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
from agent_machines.scheduler_retirement import live_tier_lock_owner
from agent_machines.windows_scheduler_query import windows_scheduler_observation_script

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
