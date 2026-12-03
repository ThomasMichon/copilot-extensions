"""Bridge ACP launches pre-approve Copilot's own permission prompts."""

from __future__ import annotations

import logging

import pytest

from agent_bridge.acp_call_log import acp_call, launch_stall_details
from agent_bridge.acp_permission_posture import preapproval_args, preapproved_target
from agent_bridge.transport import SpawnTarget


def test_auto_approve_launch_appends_allow_all() -> None:
    assert preapproval_args(["--agent", "x"], manual_permissions=False) == [
        "--agent", "x", "--allow-all",
    ]


@pytest.mark.parametrize("existing", ["--allow-all", "--yolo", "--allow-all-tools"])
def test_existing_preapproval_is_not_duplicated(existing: str) -> None:
    assert preapproval_args([existing], manual_permissions=False) == [existing]


def test_manual_permission_launch_keeps_prompts() -> None:
    target = SpawnTarget(type="local", copilot_args=["--agent", "x"])
    assert preapproved_target(target, manual_permissions=True) is target


def test_stall_details_flag_unforwarded_approval() -> None:
    class Client:
        _pending_permission_future = None

    details = launch_stall_details(Client(), [])
    assert details["permission_pending"] is False
    assert details["launch_preapproved"] is False
    assert "extension launch" in details["hint"]
    assert "hint" not in launch_stall_details(Client(), ["--allow-all"])


def test_stall_details_report_pending_manual_permission() -> None:
    class Client:
        _pending_permission_future = object()

    details = launch_stall_details(Client(), [])
    assert details["permission_pending"] is True
    assert "hint" not in details


def test_acp_call_logs_outcome(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="agent-bridge")
    with acp_call("session/new", cwd="/w"):
        pass
    with pytest.raises(TimeoutError), acp_call("session/new", cwd="/w"):
        raise TimeoutError
    messages = [record.getMessage() for record in caplog.records]
    assert any("ACP session/new: ok in" in message for message in messages)
    assert any("no result after" in message and "TimeoutError" in message for message in messages)
