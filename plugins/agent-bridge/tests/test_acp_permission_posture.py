"""Bridge ACP launches pre-approve Copilot's own permission prompts."""

from __future__ import annotations

import logging

import pytest

from agent_bridge.acp_call_log import acp_call, launch_stall_details
from agent_bridge.acp_permission_posture import preapproved_target
from agent_bridge.transport import SpawnTarget


def test_auto_approve_launch_appends_launch_only_allow_all() -> None:
    target = preapproved_target(
        SpawnTarget(type="local", copilot_args=["--agent", "x"]), manual_permissions=False,
    )
    assert target.copilot_args == ["--agent", "x", "--allow-all"]
    assert SpawnTarget.from_json(target.to_json()).copilot_args == ["--agent", "x"]


@pytest.mark.parametrize("existing", ["--allow-all", "--yolo", "--allow-all-tools"])
def test_existing_preapproval_is_not_duplicated(existing: str) -> None:
    target = SpawnTarget(type="local", copilot_args=[existing])
    assert preapproved_target(target, manual_permissions=False) is target
    assert SpawnTarget.from_json(target.to_json()).copilot_args == [existing]


def test_preapproval_is_inserted_before_literal_tail() -> None:
    target = preapproved_target(
        SpawnTarget(type="local", copilot_args=["--agent", "x", "--", "--allow-all"]),
        manual_permissions=False,
    )
    assert target.copilot_args == ["--agent", "x", "--allow-all", "--", "--allow-all"]
    assert launch_stall_details(object(), target.copilot_args)["launch_preapproved"] is True
    restored = SpawnTarget.from_json(target.to_json()).copilot_args
    assert restored == ["--agent", "x", "--", "--allow-all"]
    manual = preapproved_target(target, manual_permissions=True)
    assert manual.copilot_args == ["--agent", "x", "--", "--allow-all"]


def test_option_value_is_not_preapproval() -> None:
    original = SpawnTarget(type="local", copilot_args=["--name", "--allow-all"])
    assert launch_stall_details(object(), original.copilot_args)["launch_preapproved"] is False
    target = preapproved_target(original, manual_permissions=False)
    assert target.copilot_args == ["--name", "--allow-all", "--allow-all"]
    assert SpawnTarget.from_json(target.to_json()).copilot_args == ["--name", "--allow-all"]


def test_preapproval_inside_static_prefix_keeps_plugin_provenance() -> None:
    from agent_bridge.transport import _prepared_plugin_args

    original = SpawnTarget(
        type="local",
        static_plugin_args={"base": ["--agent", "x", "--", "tail"], "automatic": []},
        copilot_args=["--agent", "x", "--", "tail"],
    )
    target = preapproved_target(original, manual_permissions=False)
    assert target.copilot_args == ["--agent", "x", "--allow-all", "--", "tail"]
    assert _prepared_plugin_args(target, ["--plugin-dir", "p"]) == [
        "--agent", "x", "--allow-all", "--", "tail", "--plugin-dir", "p",
    ]
    manual = preapproved_target(target, manual_permissions=True)
    assert manual.copilot_args == original.copilot_args
    assert manual.static_plugin_args == original.static_plugin_args
    reloaded = SpawnTarget.from_json(target.to_json())
    assert reloaded.copilot_args == original.copilot_args
    assert reloaded.static_plugin_args == original.static_plugin_args


def test_preapproval_before_automatic_span_keeps_plugin_provenance() -> None:
    from agent_bridge.transport import _prepared_plugin_args

    target = preapproved_target(SpawnTarget(
        type="local",
        static_plugin_args={"base": ["--agent", "x"], "automatic": ["--", "old"]},
        copilot_args=["--agent", "x", "--", "old"],
    ), manual_permissions=False)
    assert target.copilot_args == ["--agent", "x", "--allow-all", "--", "old"]
    assert _prepared_plugin_args(target, ["--plugin-dir", "p"]) == [
        "--agent", "x", "--allow-all", "--plugin-dir", "p",
    ]


def test_manual_permission_launch_drops_bridge_flag() -> None:
    target = SpawnTarget(type="local", copilot_args=["--agent", "x"])
    assert preapproved_target(target, manual_permissions=True) is target
    auto = preapproved_target(target, manual_permissions=False)
    manual = preapproved_target(auto, manual_permissions=True)
    assert manual.copilot_args == ["--agent", "x"]
    assert manual.bridge_preapproved is False


def test_stall_details_delegated_permissions_are_unknown() -> None:
    class Client:
        _on_permission = object()
        _pending_permission_future = None

    details = launch_stall_details(Client(), [])
    assert details["permission_pending"] is None
    assert details["permission_delegated"] is True
    assert "hint" not in details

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
