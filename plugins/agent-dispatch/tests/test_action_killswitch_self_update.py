"""Live action inhibition must not retire the consumer that can observe clear."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.test_supervisor_daemon import FakeClient, FakeLauncher, FakeLock, _daemon, _reg


@pytest.mark.parametrize("legacy", [False, True])
def test_shared_switch_pauses_and_restores_same_supervisor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, legacy: bool
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("BOOTSTRAP_KILLSWITCH_STATE_FILE", raising=False)
    root = tmp_path / ".agent-dispatch"
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(root))
    relative = (
        ".copilot-extensions/bootstrap-killswitch.json"
        if legacy
        else ".copilot-extensions/killSwitches/bootstrap-killswitch.json"
    )
    switch = tmp_path / relative
    switch.parent.mkdir(parents=True)
    switch.write_text(json.dumps({"active": True, "reason": "temporary maintenance"}))
    clock = [0.0]
    spawned: list[object] = []
    target = tmp_path / "next-runtime" / "python"
    launcher = FakeLauncher()  # type: ignore[no-untyped-call]
    lock = FakeLock()
    daemon = _daemon(  # type: ignore[no-untyped-call]
        FakeClient([_reg("ordinary-lane")]),
        launcher,
        lock=lock,
        clock=lambda: clock[0],
        self_update_enabled=True,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: root,
        self_update_stale_target=lambda _root, _version: target,
        self_update_spawn=lambda selected, _argv: spawned.append(selected),
    )
    try:
        daemon.reconcile_once()
        lane = launcher.proc_for("ordinary-lane")
        assert lane.poll() is None
        assert daemon._maybe_self_update() is False
        assert spawned == []
        assert lane.terminated is False
        assert lock.released is False

        switch.write_text(json.dumps({"active": False}))
        clock[0] += 61.0
        assert daemon._maybe_self_update() is True
        assert spawned == [target]
    finally:
        daemon.shutdown()


@pytest.mark.parametrize("wait_stage", ["runtime-pool", "withdrawing-write"])
def test_supervisor_rechecks_before_shutdown_after_waiting_for_owned_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wait_stage: str,
) -> None:
    import os
    from agent_dispatch import supervisor_daemon, supervisor_status_io

    spawned: list[object] = []
    lock = FakeLock()
    daemon = _daemon(  # type: ignore[no-untyped-call]
        FakeClient([]), FakeLauncher(), lock=lock,  # type: ignore[no-untyped-call]
        self_update_enabled=True, self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_stale_target=lambda _root, _version: tmp_path / "next-python",
        self_update_spawn=lambda selected, _argv: spawned.append(selected),
    )
    monkeypatch.setattr(supervisor_daemon, "native_restart_unit", lambda: None)

    status_path = tmp_path / "supervisor-status.json"
    if wait_stage == "runtime-pool":
        def wait_for_owned_work(_timeout: float) -> bool:
            (tmp_path / "action-controls.json").write_text(
                '{"supervisor-self-update": {"disabled": true}}',
            )
            return True

        monkeypatch.setattr(daemon, "_await_runtime_pool_idle", wait_for_owned_work)
    else:
        pid = os.getpid()
        status_path.write_text(
            json.dumps({
                "generation": {"pid": pid, "start_token": "live-birth"},
                "cycle_state": "completed",
            }),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            supervisor_status_io, "runtime_status_path", lambda _scope: status_path,
        )
        monkeypatch.setattr(
            supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
        )
        real_atomic_write = supervisor_status_io._atomic_write_text
        inhibited_written = [False]

        def inhibit_during_withdrawing_write(path: Path, text: str, *, pid: int) -> None:
            real_atomic_write(path, text, pid=pid)
            if not inhibited_written[0] and '"handoff_phase": "withdrawing"' in text:
                inhibited_written[0] = True
                (tmp_path / "action-controls.json").write_text(
                    '{"supervisor-self-update": {"disabled": true}}',
                )

        monkeypatch.setattr(
            supervisor_status_io, "_atomic_write_text", inhibit_during_withdrawing_write,
        )

    try:
        assert daemon._maybe_self_update() is False
        assert spawned == []
        assert lock.released is False
        assert daemon._self_update_last_spawn is None
        if wait_stage == "withdrawing-write":
            assert daemon._cycle_status_future is not None
            daemon._cycle_status_future.result(timeout=2.0)
            written, err = supervisor_status_io.read_status(status_path)
            assert err is None and written is not None
            assert "handoff_phase" not in written
    finally:
        daemon.shutdown()
