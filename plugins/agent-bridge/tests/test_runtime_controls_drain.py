"""Verify private drain cleanup when exact retirement refuses admission."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from dataclasses import replace
from typing import Any

import pytest
from test_runtime_controls import CapturedFixture, configure, listener, publish, request
from test_runtime_restore import captured as captured
from test_runtime_transfer import MemoryChannel
from zdd import diagnostics
from zdd.private_protocol import Deadline, PrivateIPCError, Refusal
from zdd.private_receiver import Operation

from agent_bridge.runtime_controls import RuntimeControls
from agent_bridge.runtime_transfer import _self


@pytest.mark.parametrize("already_draining", [False, True])
@pytest.mark.parametrize("refusal", ["capacity", "read-failure", "deadline", "final-deadline"])
def test_private_drain_restores_prior_gate_if_second_custody_check_refuses(
    captured: CapturedFixture, monkeypatch: pytest.MonkeyPatch, already_draining: bool, refusal: str,
) -> None:
    app, origins = configure(captured, monkeypatch)

    async def scenario() -> None:
        with listener() as sock:
            controls = RuntimeControls(app, sock, origins)
            old = replace(controls.endpoint(), generation=1)
            parent_start = diagnostics.process_start_time(os.getppid())
            assert parent_start
            new = replace(old, pid=os.getppid(), process_start_time=parent_start, generation=2)
            publish(origins.config_root, new, old)
            manager = app.state.session_manager
            if already_draining:
                manager.set_private_draining(True)
            prior = manager.drain_status()
            deadline = Deadline(2)
            checks = 0

            def recheck() -> bool:
                nonlocal checks
                checks += 1
                if checks == 1:
                    return False
                if refusal == "deadline":
                    monkeypatch.setattr(deadline, "_expires", 0)
                    return False
                if refusal == "final-deadline":
                    return False
                if refusal == "read-failure":
                    raise sqlite3.OperationalError("fixture read failure")
                return True

            monkeypatch.setattr(manager, "exact_end_cutover_blocked", recheck, raising=False)
            if refusal == "final-deadline":
                original = controls._receiver._callbacks[Operation.DRAIN]

                def expire_after_callback() -> Any:
                    result = original()
                    monkeypatch.setattr(deadline, "_expires", 0)
                    return result

                monkeypatch.setitem(controls._receiver._callbacks, Operation.DRAIN, expire_after_callback)
            with pytest.raises(PrivateIPCError) as caught:
                controls.execute(
                    MemoryChannel(_self()), request(controls, old, Operation.DRAIN, active=new, deadline=deadline),
                )
            if refusal.endswith("deadline"):
                assert caught.value.reason is Refusal.DEADLINE
            assert checks == 2
            assert manager.is_draining is already_draining and manager._drain_private is already_draining
            assert manager._drain_watchdog is None
            assert manager.drain_status()["since"] == prior["since"]

    asyncio.run(scenario())
