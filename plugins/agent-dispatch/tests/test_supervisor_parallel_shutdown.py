"""Regression tests for parallel unit teardown in SupervisorDaemon.shutdown()."""

from __future__ import annotations

import subprocess
import threading
import time
from typing import Any

import pytest

from agent_dispatch.companion import (
    CompanionError,
    CompanionIndeterminate,
    CompanionLaunch,
    CompanionProcess,
    CompanionResolution,
    ManagedLaunchSnapshot,
)
from agent_dispatch.registrations import RegistrationKind
from agent_dispatch.supervisor_daemon import SupervisorDaemon
from agent_dispatch.supervisor_registration import ManagedUnit, _spec_fingerprint


class _NoopClient:
    def list_registrations(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []


def _reg(rid: str, *, kind: str = RegistrationKind.SUPERVISED_LANE) -> dict[str, Any]:
    return {
        "id": rid,
        "kind": kind,
        "spec": {"repo": "example.com/acme/widget"},
        "enabled": True,
        "paused": False,
    }


def _resolution(rid: str) -> CompanionResolution:
    return CompanionResolution(
        registration=_reg(rid, kind=RegistrationKind.PLUGIN_COMPANION),
        command=("companion", "--serve"),
        stop_command=None,
        health_probe=None,
        cwd=".",
        environment={},
        startup_timeout=5.0,
        stop_timeout=5.0,
        health_timeout=5.0,
        managed_snapshot=None,
    )


def test_shutdown_terminates_non_companion_units_in_parallel_with_shared_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """shutdown() signals terminate() across all live non-companion units before
    waiting, shares one bounded deadline across them, and keeps any still-alive
    unit in _units during source_withdrawing (fail-closed)."""
    import agent_dispatch.supervisor_daemon as supervisor_daemon_module

    monkeypatch.setattr(supervisor_daemon_module, "_UNIT_STOP_TIMEOUT_SECONDS", 0.25)
    events: list[str] = []

    class DelayedProc:
        def __init__(self, rid: str, *, stuck: bool = False) -> None:
            self.rid = rid
            self.stuck = stuck
            self._rc: int | None = None
            self.wait_timeouts: list[float | None] = []

        def poll(self) -> int | None:
            return self._rc

        def terminate(self) -> None:
            events.append(f"term:{self.rid}")

        def wait(self, timeout: float | None = None) -> int:
            events.append(f"wait:{self.rid}")
            self.wait_timeouts.append(timeout)
            if self.stuck:
                if timeout and timeout > 0:
                    time.sleep(timeout)
                raise subprocess.TimeoutExpired(cmd=self.rid, timeout=timeout or 0.0)
            time.sleep(0.05)
            self._rc = -15
            return -15

    rids = ["u1", "u2", "u3", "u4"]
    stuck_rids = {"u2", "u3", "u4"}
    procs: dict[str, DelayedProc] = {}
    daemon = SupervisorDaemon(_NoopClient(), "fixture-machine")
    for rid in rids:
        reg = _reg(rid)
        proc = DelayedProc(rid, stuck=(rid in stuck_rids))
        procs[rid] = proc
        daemon._units[rid] = ManagedUnit(
            registration_id=rid,
            kind=RegistrationKind.SUPERVISED_LANE,
            fingerprint=_spec_fingerprint(reg),
            registration=reg,
            proc=proc,
        )

    daemon._source_handoff = {"phase": "withdrawing"}
    started = time.monotonic()
    daemon.shutdown()
    elapsed = time.monotonic() - started

    first_wait = next(i for i, entry in enumerate(events) if entry.startswith("wait:"))
    assert events[:first_wait] == [f"term:{rid}" for rid in rids]
    # Shared 0.25s deadline caps total wait well below per-unit 3 * 0.25s + 0.05s = 0.80s,
    # and subsequent stuck units only receive the exhausted remainder.
    assert elapsed < 0.55
    assert procs["u3"].wait_timeouts and (procs["u3"].wait_timeouts[0] or 0.0) < 0.05
    assert procs["u4"].wait_timeouts and (procs["u4"].wait_timeouts[0] or 0.0) < 0.05
    # Fail-closed under source_withdrawing: stuck units stay in _units, exited u1 clears.
    assert set(daemon._units) == stuck_rids


def test_shutdown_stops_companion_units_in_parallel_and_preserves_fail_closed() -> None:
    """Multiple PLUGIN_COMPANION units stop concurrently during shutdown(), and
    a failing companion remains in _units while source_withdrawing is active."""
    rids = ["c1", "c2", "c3", "c4"]
    barrier = threading.Barrier(len(rids), timeout=2.0)

    class FakeCompanionProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self._rc: int | None = None

        def poll(self) -> int | None:
            return self._rc

        def terminate(self) -> None:
            self._rc = -15

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return self._rc or 0

    class ParallelCompanionController:
        def __init__(self) -> None:
            self.stopped: list[str] = []
            self._lock = threading.Lock()

        def resolve(
            self, registration: dict[str, Any], *, machine: str | None, env: str,
        ) -> CompanionResolution | None:
            del registration, machine, env
            return None

        def launch(
            self, resolution: CompanionResolution, *, fingerprint: str,
        ) -> CompanionLaunch:
            del resolution, fingerprint
            raise CompanionError("unused in shutdown test")

        def health(self, resolution: CompanionResolution) -> bool | None:
            del resolution
            return True

        def stop(self, resolution: CompanionResolution, process: CompanionProcess) -> None:
            rid = str(resolution.registration["id"])
            # Raises BrokenBarrierError if companions are stopped serially.
            barrier.wait()
            if rid == "c3":
                raise CompanionIndeterminate("c3 stop timed out")
            process.terminate()
            with self._lock:
                self.stopped.append(rid)

        def retire_crashed(
            self, resolution: CompanionResolution, process: CompanionProcess,
        ) -> None:
            del resolution
            process.terminate()

        def reconcile_receipts(self, adopted_registration_ids: set[str]) -> None:
            del adopted_registration_ids

        def selected_managed(self, registration_id: str) -> ManagedLaunchSnapshot | None:
            del registration_id
            return None

        def forget_managed(self, registration_id: str) -> None:
            del registration_id

        def recover_live(self, snapshot: ManagedLaunchSnapshot) -> CompanionLaunch | None:
            del snapshot
            return None

        def retire_managed(self, registration_id: str) -> None:
            del registration_id

        def prepare_managed(self, snapshot: ManagedLaunchSnapshot) -> None:
            del snapshot

        def cleanup_managed(self) -> None:
            return None

    controller = ParallelCompanionController()
    daemon = SupervisorDaemon(
        _NoopClient(), "fixture-machine", companion_controller=controller,
    )
    for index, rid in enumerate(rids, start=1):
        res = _resolution(rid)
        daemon._units[rid] = ManagedUnit(
            registration_id=rid,
            kind=RegistrationKind.PLUGIN_COMPANION,
            fingerprint=_spec_fingerprint(res.registration),
            registration=res.registration,
            companion_resolution=res,
            proc=FakeCompanionProc(pid=1000 + index),
        )

    daemon._source_handoff = {"phase": "withdrawing"}
    daemon.shutdown()

    assert set(controller.stopped) == {"c1", "c2", "c4"}
    assert set(daemon._units) == {"c3"}
