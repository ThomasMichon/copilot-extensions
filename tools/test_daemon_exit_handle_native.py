"""Qualify denied-stop cleanup on a real, contained Windows process handle."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

if TYPE_CHECKING:
    from agent_procutil.daemon_instances import DaemonInstanceReceipt

pytestmark = [
    pytest.mark.portfolio_tier("T3"),
    pytest.mark.effect("filesystem"),
    pytest.mark.effect("process"),
    pytest.mark.skipif(
        os.name != "nt" or os.environ.get("COPILOT_EXTENSIONS_TEST_CONTAINED") != "1",
        reason="requires native Windows under the canonical process-tree owner",
    ),
]


@pytest.mark.parametrize(
    "self_exits",
    [
        pytest.param(True, id="exit-observed"),
        pytest.param(False, id="still-live-held"),
    ],
)
def test_windows_daemon_cleanup_observes_original_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    self_exits: bool,
) -> None:
    source = Path(__file__).resolve().parents[1] / "libs" / "agent-procutil" / "src"
    monkeypatch.syspath_prepend(str(source))
    from agent_procutil import daemon_broker, no_window_kwargs
    from agent_procutil.daemon_instances import (
        TEST_CONTEXT_ENV,
        DaemonInstanceSpec,
        DaemonLeasePolicy,
        cancel_instance_reservation,
        daemon_test_lifecycle,
        reserve_instance,
    )

    assert Path(daemon_broker.__file__).resolve().is_relative_to(source)
    runtime = (tmp_path / "fixture").resolve()
    runtime.mkdir()
    registry = (tmp_path / "registry").resolve()
    native = daemon_broker._kernel32()
    interpreter = str(
        Path(getattr(sys, "_base_executable", sys.executable)).resolve(strict=True)
    )
    with daemon_test_lifecycle(
        owner="daemon-exit-handle-fixture",
        registry_root=registry,
        lease=DaemonLeasePolicy(1, 1),
        deadline=time.monotonic() + 15,
    ) as lifecycle_environment:
        receipt = reserve_instance(
            DaemonInstanceSpec(
                "daemon-exit-handle-fixture",
                runtime,
                Path(__file__).resolve(),
                purpose="unattended-test",
            ),
            # Override only this record; the test stays in the runner's outer Job.
            environment=lifecycle_environment,
        )
        assert receipt.registry_root == registry
        assert (
            os.environ.get(TEST_CONTEXT_ENV) != lifecycle_environment[TEST_CONTEXT_ENV]
        )
        try:
            child = subprocess.Popen(  # noqa: S603 - selected Python and a fixed fixture body.
                [
                    interpreter,
                    "-I",
                    "-S",
                    "-B",
                    "-c",
                    "import sys; sys.stdin.buffer.read(1); raise SystemExit(23)",
                ],
                cwd=runtime,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **no_window_kwargs(),
            )
        except OSError:
            cancel_instance_reservation(receipt, creation_refused=True)
            raise
        _qualify_pinned_cleanup(
            child, receipt, native, monkeypatch, record_property, self_exits
        )


def _qualify_pinned_cleanup(
    child: subprocess.Popen[bytes],
    receipt: DaemonInstanceReceipt,
    native: Any,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    self_exits: bool,
) -> None:
    from agent_procutil import _daemon_instance_identity as identity
    from agent_procutil import daemon_broker
    from agent_procutil.daemon_instances import (
        InstanceCleanupResult,
        bind_instance,
        cleanup_instance,
        inspect_instances,
    )

    registry = receipt.registry_root
    pipe = child.stdin
    assert pipe is not None
    opened: list[int] = []
    closed: list[int] = []
    denied: list[int] = []
    waits: list[tuple[int, int, int]] = []
    first: InstanceCleanupResult | None = None
    try:
        bind_instance(receipt, child.pid)
        (lease,) = inspect_instances(registry)
        hard_expiry = float(lease["hard_deadline"])
        lease_wait = max(0.0, hard_expiry - time.time() + 0.05)
        assert lease_wait <= 1.1
        time.sleep(lease_wait)
        assert time.time() >= hard_expiry
        (row,) = inspect_instances(registry)
        birth = row["birth"]
        assert row["pid"] == str(child.pid)
        assert row["state"] == "bound"
        assert float(row["hard_deadline"]) == hard_expiry

        def open_process(access: int, inherit: bool, pid: int) -> int:
            assert access == daemon_broker._PROCESS_ACCESS
            assert not inherit and pid == child.pid
            handle = cast(int, native.OpenProcess(access, inherit, pid))
            assert handle
            opened.append(handle)
            return handle

        def observe(handle: int, milliseconds: int) -> int:
            assert opened == [handle]
            outcome = cast(int, native.WaitForSingleObject(handle, milliseconds))
            waits.append((handle, milliseconds, outcome))
            return outcome

        def deny_stop(handle: int, _exit_code: int) -> bool:
            # Only the rare denied-then-exit timing is injected; observe the real child.
            assert opened == [handle] and waits
            assert identity._windows_birth(handle) == birth
            assert all(
                ms == 0 and result == daemon_broker._WAIT_TIMEOUT
                for _, ms, result in waits
            )
            denied.append(handle)
            if self_exits:
                pipe.write(b"x")
                pipe.flush()
            daemon_broker._windows_ctypes.set_last_error(5)
            return False

        def close_handle(handle: int) -> bool:
            assert opened == [handle]
            closed.append(handle)
            return bool(native.CloseHandle(handle))

        with monkeypatch.context() as injected:
            injected.setattr(
                daemon_broker,
                "_kernel32",
                lambda: SimpleNamespace(
                    OpenProcess=open_process,
                    TerminateProcess=deny_stop,
                    WaitForSingleObject=observe,
                    GetExitCodeProcess=native.GetExitCodeProcess,
                    CloseHandle=close_handle,
                ),
            )
            first = cleanup_instance(receipt, deadline=time.monotonic() + 4)
        assert len(opened) == 1 and opened == denied == closed
        (bounded,) = [(ms, outcome) for _, ms, outcome in waits if ms > 0]
        assert bounded[0] <= 4000
        if self_exits:
            assert bounded[1] == 0
            assert (first.status, first.reason) == ("settled", "process-exit-observed")
            assert not receipt.record_path.exists()
        else:
            assert bounded[1] == daemon_broker._WAIT_TIMEOUT
            assert (first.status, first.reason) == ("held", "PermissionError")
            assert inspect_instances(registry) == [row]
            assert child.poll() is None
    finally:
        pipe.close()
        exit_code = child.wait(timeout=5)
        terminal = (
            cleanup_instance(receipt, terminate=False, deadline=time.monotonic() + 3)
            if receipt.record_path.exists()
            else first
        )
    assert exit_code == 23 and identity.identity_state(child.pid, birth) == "dead"
    assert terminal is not None and (terminal.status, terminal.reason) == (
        "settled",
        "process-exit-observed",
    )
    residual = inspect_instances(registry)
    assert not residual
    record_property(
        "native_handle_cleanup",
        json.dumps(
            {
                "injected_stop_error": 5,
                "initial_wait_result": waits[0][2],
                "bounded_wait_result": bounded[1],
                "same_native_handle": opened == denied == closed,
                "first_receipt": [first.status, first.reason],
                "terminal_receipt": [terminal.status, terminal.reason],
                "child_exit_code": exit_code,
                "remaining_fixture_records": len(residual),
            },
            sort_keys=True,
        ),
    )
