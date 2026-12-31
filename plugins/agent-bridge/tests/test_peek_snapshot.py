"""Tests for the Copilot-free session peek (peek_snapshot.py + target_exec.py)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn, cast

import pytest

from agent_bridge import peek_snapshot as ps
from agent_bridge import target_exec as tx
from agent_bridge.mux_turn_state import fold_mux_turn


def _write_session(root: str, acp_id: str, events: list[dict[str, Any]]) -> str:
    sdir = os.path.join(root, acp_id)
    os.makedirs(sdir)
    with open(os.path.join(sdir, "events.jsonl"), "w", encoding="utf-8") as fh:
        for e in events:
            fh.write(json.dumps(e) + "\n")
    return sdir


_ACP = "079691b3-9bb3-470e-ab1c-e4f628e11062"


def _events(*, resumed: bool = False, shutdown: str | None = None) -> list[dict[str, Any]]:
    evs: list[dict[str, Any]] = [
        {"type": "session.start", "data": {}, "timestamp": "2026-08-14T00:00:00Z"},
        {"type": "session.model_change", "data": {"modelId": "claude-opus-4.8"},
         "timestamp": "2026-08-14T00:00:01Z"},
        {"type": "system.message", "data": {"text": "You are the CLI. " * 50},
         "timestamp": "2026-08-14T00:00:02Z"},
        {"type": "user.message", "data": {"content": "Reply READY"},
         "timestamp": "2026-08-14T00:00:03Z"},
        {"type": "assistant.message", "data": {"content": [{"text": "READY"}]},
         "timestamp": "2026-08-14T00:00:04Z"},
        {"type": "session.usage_checkpoint",
         "data": {"totalPremiumRequests": 2, "totalNanoAiu": 11346730000},
         "timestamp": "2026-08-14T00:00:05Z"},
    ]
    if resumed:
        evs.append({"type": "session.resume", "data": {},
                    "timestamp": "2026-08-14T00:01:00Z"})
    if shutdown:
        evs.append({"type": "session.shutdown", "data": {"shutdownType": shutdown},
                    "timestamp": "2026-08-14T00:02:00Z"})
    return evs


def test_driver_compiles() -> None:
    compile(ps._DRIVER, "<driver>", "exec")


def test_snapshot_local_parses_transcript(tmp_path: Path) -> None:
    root = str(tmp_path)
    _write_session(root, _ACP, _events(shutdown="routine"))
    snap = ps.snapshot_local(_ACP, session_state_root=root)
    assert snap["ok"] is True
    assert snap["acp_session_id"] == _ACP
    assert snap["turns"] == 1
    assert snap["model"] == "claude-opus-4.8"
    assert snap["usage"]["premium_requests"] == 2
    # system prompt is excluded from the recent tail (user+assistant only)
    roles = [m["role"] for m in snap["recent_messages"]]
    assert "system" not in roles
    assert roles == ["user", "assistant"]
    assert snap["lifecycle"]["clean_shutdown"] is True


def test_snapshot_local_missing_session(tmp_path: Path) -> None:
    snap = ps.snapshot_local(_ACP, session_state_root=str(tmp_path))
    assert snap["ok"] is False


def test_reuse_verdict_risky_on_resume_without_clean_shutdown(tmp_path: Path) -> None:
    root = str(tmp_path)
    _write_session(root, _ACP, _events(resumed=True))  # resume, no shutdown
    snap = ps.snapshot_local(_ACP, session_state_root=root)
    verdict, reason = ps.reuse_verdict(snap)
    assert verdict == "risky"
    assert "clean shutdown" in reason


def test_reuse_verdict_reusable(tmp_path: Path) -> None:
    root = str(tmp_path)
    _write_session(root, _ACP, _events(shutdown="routine"))
    verdict, _ = ps.reuse_verdict(snap := ps.snapshot_local(_ACP, session_state_root=root))
    assert snap["ok"] and verdict == "reusable"


def test_reuse_verdict_none_when_no_transcript() -> None:
    verdict, _ = ps.reuse_verdict({"ok": False, "reason": "x"})
    assert verdict == "none"


def test_build_peek_command_rejects_injection() -> None:
    with pytest.raises(ValueError):
        ps.build_peek_command("bad; rm -rf /")
    cmd = ps.build_peek_command(_ACP)
    assert ps.RESULT_MARKER in cmd  # empty-result fallback marker embedded


def test_parse_peek_result_ignores_noise() -> None:
    good = json.dumps({"ok": True, "turns": 3})
    out = f"login banner\nsome hook noise\n{ps.RESULT_MARKER}{good}\ntrailing\n"
    snap = ps.parse_peek_result(out)
    assert snap["ok"] is True and snap["turns"] == 3
    assert ps.parse_peek_result("no marker here")["ok"] is False


def test_target_kind_and_name() -> None:
    cs = {"agent_name": "codespace:my-cs"}
    assert tx.target_kind(cs) == "codespace"
    assert tx.codespace_name(cs) == "my-cs"
    assert tx.target_kind({"agent_name": "local-agent", "target_type": "local"}) == "local"
    assert tx.target_kind({"target_type": "command"}) == "local"
    # A real container session persists target_type: "command" (the generic
    # provider-driven type) -- only its agent_name prefix distinguishes it.
    # Without checking that prefix, this fell through to "local" (#2042
    # follow-up), defeating any non-local-kind gate regardless of what it
    # checks.
    assert tx.target_kind({
        "agent_name": "container:my-container", "target_type": "command",
    }) == "container"


def test_exec_bash_on_target_unsupported_transport() -> None:
    with pytest.raises(tx.TargetExecError):
        tx.exec_bash_on_target({"target_type": "ssh"}, "echo hi", timeout=5)


@pytest.mark.parametrize("exit_code, stderr, expected", [
    (75, "[BUSY] An SSH operation is already in progress", r"\[BUSY\]"),
    (255, "", "exit 255"),
])
def test_codespace_exec_reports_failure_before_transcript_output(
    monkeypatch: pytest.MonkeyPatch, exit_code: int, stderr: str, expected: str,
) -> None:
    import subprocess

    calls: list[list[str]] = []
    monkeypatch.setattr("agent_bridge.target_exec.shutil.which", lambda _name: "synthetic-provider")

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, exit_code, stdout="", stderr=stderr)

    monkeypatch.setattr("agent_bridge.target_exec.subprocess.run", run)
    with pytest.raises(tx.TargetExecError, match=expected):
        tx.exec_bash_on_target(
            {"agent_name": "codespace:synthetic"}, "read-transcript", timeout=5,
        )
    assert len(calls) == 1
    assert "--force" not in calls[0]


def test_codespace_exec_preserves_output_from_nonzero_remote_command(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    output = 'PEEK_JSON:{"ok": false, "reason": "transcript unavailable"}\n'
    monkeypatch.setattr("agent_bridge.target_exec.shutil.which", lambda _name: "synthetic-provider")
    monkeypatch.setattr(
        "agent_bridge.target_exec.subprocess.run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 1, stdout=output, stderr="remote command failed",
        ),
    )
    assert tx.exec_bash_on_target(
        {"agent_name": "codespace:synthetic"}, "read-transcript", timeout=5,
    ) == output


def test_codespace_busy_error_preserves_incumbent_lock_in_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import sys

    from ssh_manager import TargetLock

    run = subprocess.run
    provider = """
import sys
from pathlib import Path
from ssh_manager import TargetBusyError, TargetLock
try:
    TargetLock(sys.argv[3], directory=Path(sys.argv[1])).acquire()
except TargetBusyError as error:
    print(error.user_message(), file=sys.stderr)
    raise SystemExit(75)
raise SystemExit("unexpected target acquisition")
"""
    lock = TargetLock("synthetic", op="session-host", directory=tmp_path)
    with lock:
        original = lock.path.read_bytes()
        monkeypatch.setattr("agent_bridge.target_exec.shutil.which", lambda _name: sys.executable)

        def invoke_provider(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return run(
                [sys.executable, "-c", provider, str(tmp_path), *argv[1:]], **kwargs,
            )

        monkeypatch.setattr("agent_bridge.target_exec.subprocess.run", invoke_provider)
        with pytest.raises(tx.TargetExecError, match=r"exit 75.*\[BUSY\]"):
            tx.exec_bash_on_target(
                {"agent_name": "codespace:synthetic"}, "read-transcript", timeout=5,
            )
        assert lock.path.read_bytes() == original


def test_cmd_peek_container_target_fails_closed_instead_of_reading_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A container (or any non-local, non-codespace) target must never fall
    back to reading THIS host's local events.jsonl -- that transcript lives on
    the remote target, not here. It must fail closed via TargetExecError
    instead of silently returning a wrong-filesystem snapshot.
    """
    import argparse

    from agent_bridge import __main__ as main_mod
    from agent_bridge.session_maintenance_cli import _cmd_peek

    session = {
        "session_id": "s1",
        "agent_name": "container:odsp-web-1",
        # A real container session persists target_type: "command" (the
        # generic provider-driven type) -- the container/codespace distinction
        # lives only in the agent_name prefix. Using "command" here (not the
        # unrealistic "container") is what actually exercises target_kind()'s
        # prefix check end-to-end.
        "target_type": "command",
        "acp_session_id": _ACP,
    }

    class FakeClient:
        def get_session(self, _target: str) -> dict[str, str]:
            return session

        def list_sessions(self) -> list[dict[str, str]]:
            return [session]

    def get_client(*, ensure: bool) -> FakeClient:
        assert ensure is False
        return FakeClient()

    monkeypatch.setattr(main_mod, "_get_client", get_client)

    def _forbidden_snapshot_local(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise AssertionError(
            "snapshot_local must not be used for a non-local target"
        )

    monkeypatch.setattr(ps, "snapshot_local", _forbidden_snapshot_local)

    args = argparse.Namespace(
        target="s1", tail=400, recent=8, message_chars=400,
        timeout=90.0, stale_hours=6.0, json=False,
    )

    with pytest.raises(SystemExit) as exc_info:
        _cmd_peek(args)
    assert exc_info.value.code == 1


# -- presence ------------------------------------------------------------------------


def _ev(kind: str, at: int, **data: Any) -> dict[str, Any]:
    return {"type": kind, "data": data, "id": f"e{at}", "timestamp": f"2026-10-06T00:00:{at:02}Z"}


def _presence(tmp_path: Path, events: list[dict[str, Any]], *, raw_tail: str = "") -> dict[str, Any]:
    root = str(tmp_path)
    sdir = _write_session(root, _ACP, events)
    if raw_tail:
        with open(os.path.join(sdir, "events.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(raw_tail)
    snap = ps.snapshot_local(_ACP, session_state_root=root)
    assert snap["ok"] is True
    return cast(dict[str, Any], snap["presence"])


_TURN = [_ev("session.start", 0), _ev("user.message", 1, content="go", agentMode="interactive"),
         _ev("assistant.turn_start", 2, turnId="1")]


@pytest.mark.parametrize("tail, state", [
    ([], "busy"),
    ([_ev("tool.execution_start", 3), _ev("assistant.message", 4, content="working")], "busy"),
    ([_ev("assistant.turn_end", 3, turnId="1")], "awaiting_input"),
    ([_ev("permission.requested", 3, requestId="r1", agentMode="interactive")], "awaiting_input"),
    ([_ev("permission.requested", 3, requestId="r1"), _ev("permission.completed", 4, requestId="r1")], "busy"),
    ([_ev("assistant.turn_end", 3), _ev("session.shutdown", 4, shutdownType="routine")], "absent"),
])
def test_presence_follows_the_transcript(tmp_path: Path, tail: list[dict[str, Any]], state: str) -> None:
    assert _presence(tmp_path, _TURN + tail)["state"] == state


def test_an_ended_turn_is_idle_in_autopilot_and_awaiting_input_when_interactive(tmp_path: Path) -> None:
    ended = _ev("assistant.turn_end", 9)
    auto = _presence(tmp_path / "a", [*_TURN, _ev("session.mode_changed", 5, previousMode="interactive",
                                                     newMode="autopilot"), ended])
    assert (auto["state"], auto["mode"]) == ("idle", "autopilot")
    steered = _presence(tmp_path / "b", [_ev("session.start", 0),
                                         _ev("user.message", 1, agentMode="autopilot"), ended])
    assert steered["state"] == "idle"
    plain = _presence(tmp_path / "c", [_ev("session.start", 0), _ev("user.message", 1), ended])
    assert (plain["state"], plain["mode"]) == ("awaiting_input", "interactive")


def test_an_unanswered_permission_outlives_later_events(tmp_path: Path) -> None:
    p = _presence(tmp_path, [*_TURN, _ev("permission.requested", 3, requestId="r1"),
                             _ev("assistant.turn_end", 4)])
    assert (p["state"], p["pending_permissions"]) == ("awaiting_input", 1)


@pytest.mark.parametrize("boundary", ["assistant.idle", "session.idle", "session.reset"])
def test_only_an_explicit_root_boundary_clears_unanswered_permission(
    tmp_path: Path, boundary: str,
) -> None:
    request = _ev("permission.requested", 3, requestId="r1")
    nested = {**_ev(boundary, 5), "agentId": "nested"}
    cleared = _ev(boundary, 6)
    pending = _presence(tmp_path / "pending", [*_TURN, request, _ev("assistant.turn_end", 4), nested])
    assert (pending["state"], pending["pending_permissions"]) == ("awaiting_input", 1)
    observed = _presence(tmp_path / "settled", [*_TURN, request, cleared])
    assert (observed["state"], observed["pending_permissions"]) == (
        "unknown" if boundary == "session.reset" else "idle", 0,
    )
    nested_work = {**_ev("tool.execution_start", 7), "agentId": "nested"}
    assert _presence(tmp_path / "late-nested", [*_TURN, request, cleared, nested_work]) == observed


def test_nested_and_unmatched_permission_events_do_not_settle_root_requests(tmp_path: Path) -> None:
    root = _ev("permission.requested", 3, requestId="root")
    nested = {**_ev("permission.requested", 4, requestId="nested"), "agentId": "child"}
    misleading = _ev("permission.completed", 5, requestId="root", parentToolCallId="nested-call")
    unmatched = _ev("permission.completed", 6, requestId="another")
    cases = [*_TURN, root, nested, misleading, unmatched, _ev("assistant.turn_end", 7)]
    pending = _presence(tmp_path / "pending", cases)
    assert (pending["state"], pending["pending_permissions"]) == ("awaiting_input", 1)
    done = _presence(tmp_path / "done", [*cases, _ev("permission.completed", 8, requestId="root")])
    assert (done["state"], done["pending_permissions"], done["last_event"]) == (
        "awaiting_input", 0, "assistant.turn_end",
    )


@pytest.mark.parametrize("idle_event", ["assistant.idle", "session.idle"])
def test_late_ask_user_completion_cannot_reopen_explicit_idle(tmp_path: Path, idle_event: str) -> None:
    observed = _presence(tmp_path, [*_TURN,
        _ev("tool.execution_start", 3, toolName="ask_user", toolCallId="call"),
        _ev("assistant.turn_end", 4),
        _ev(idle_event, 5),
        _ev("tool.execution_complete", 6, toolCallId="call"),
    ])
    assert (observed["state"], observed["last_event"]) == ("idle", idle_event)


def test_live_activity_comparison_uses_instants_and_does_not_promote_bad_clocks() -> None:
    earlier = "2026-01-01T00:00:00Z"
    later = "2025-12-31T19:00:00.500000-05:00"
    assert ps._pick_newer_iso(earlier, later) == later
    assert ps._pick_newer_iso(later, earlier) == later
    assert ps._pick_newer_iso(later, "unknown") == later
    assert ps._pick_newer_iso(None, "unknown") is None


@pytest.mark.parametrize("event, key", [("user_input", "requestId"), ("elicitation", "toolCallId")])
def test_root_input_notifications_stay_pending_until_matched(
    tmp_path: Path, event: str, key: str,
) -> None:
    requested = _ev(f"{event}.requested", 3, **{key: "r1"})
    completed = _ev(f"{event}.completed", 5, requestId="r1" if key == "requestId" else "other",
                    **({"toolCallId": "r1"} if key == "toolCallId" else {}))
    # A request is presence-bearing even when there is no explicit turn start.
    p = _presence(tmp_path / "pending", [_TURN[0], requested, _ev(f"{event}.completed", 4, requestId="other")])
    assert (p["state"], p["reason"]) == ("awaiting_input", "an ask_user request is unanswered")
    assert _presence(tmp_path / "done", _TURN + [requested, completed])["state"] == "busy"


def test_ask_user_tool_and_input_notification_resolve_independently(tmp_path: Path) -> None:
    ask = _ev("tool.execution_start", 3, toolName="ask_user", toolCallId="call")
    end_ask = _ev("tool.execution_complete", 5, toolCallId="call")
    request = _ev("elicitation.requested", 4, requestId="request")
    response = _ev("elicitation.completed", 7, requestId="request")
    assert _presence(tmp_path / "tool", _TURN + [ask, end_ask])["state"] == "busy"
    assert _presence(tmp_path / "request", _TURN + [ask, request, end_ask])["state"] == "awaiting_input"
    settled = [_ev("session.mode_changed", 6, newMode="autopilot"), _ev("assistant.turn_end", 6)]
    assert _presence(tmp_path / "settled", _TURN + [ask, request, *settled, end_ask, response])["state"] == "idle"
    gone = _presence(tmp_path / "gone", _TURN + [ask, _ev("session.shutdown", 4)])
    assert gone["state"] == "absent"


def test_same_transcript_keeps_colliding_input_families_independent(tmp_path: Path) -> None:
    turns = [
        _ev("session.start", 0), _ev("user.message", 1, agentMode="autopilot"),
        _ev("user_input.requested", 2, requestId="shared"),
        _ev("elicitation.completed", 3, requestId="shared"), _ev("assistant.turn_end", 4),
    ]
    _write_session(str(tmp_path), _ACP, turns)
    disk = ps.snapshot_local(_ACP, session_state_root=str(tmp_path))
    mux_turn = fold_mux_turn(turns, started=0)
    assert mux_turn is not None
    state, timestamp = mux_turn
    assert ps._parse_ts(disk["presence"]["last_event_at"]) == timestamp
    observed = ps.merge_live_represented_snapshot(
        disk, {"state": {"at_rest": True}},
        live_registration={"turn_state": state, "turn_state_source": "mux", "last_activity_at": timestamp},
    )
    assert observed["presence"]["state"] == "awaiting_input"
    assert disk["presence"]["state"] == "awaiting_input"


@pytest.mark.parametrize("marker", [
    {"agentId": "sub"},
    {"data": {"agentId": "sub"}},
    {"data": {"parentToolCallId": "parent"}},
])
def test_sub_agent_input_does_not_make_the_parent_await_input(
    tmp_path: Path, marker: dict[str, Any],
) -> None:
    def nested(event: dict[str, Any]) -> dict[str, Any]:
        return {**event, **marker, "data": {**event["data"], **marker.get("data", {})}}

    events = [nested(_ev("tool.execution_start", 3, toolName="ask_user", toolCallId="nested")),
              nested(_ev("user_input.requested", 4, requestId="nested"))]
    assert _presence(tmp_path, _TURN + events)["state"] == "busy"


def test_only_events_since_the_last_resume_count(tmp_path: Path) -> None:
    """A permission left pending before a shutdown and resume is no longer asked."""
    p = _presence(tmp_path, [*_TURN, _ev("permission.requested", 3, requestId="old"),
                             _ev("session.shutdown", 4), _ev("session.resume", 5),
                             _ev("user.message", 6), _ev("assistant.turn_end", 7)])
    assert (p["state"], p["pending_permissions"]) == ("awaiting_input", 0)
    assert p["last_event"] == "assistant.turn_end"


def test_a_partial_last_line_is_unknown(tmp_path: Path) -> None:
    p = _presence(tmp_path, _TURN, raw_tail='{"type": "tool.execution_sta')
    assert p["state"] == "unknown" and "partial" in p["reason"]


def test_a_unicode_line_separator_inside_a_record_is_not_a_record_break(tmp_path: Path) -> None:
    """JSONL records end at ``\\n`` only: a raw U+2028/U+2029 in a valid final message
    is part of that record, not a malformed fragment -- and non-ASCII text (U+2603)
    survives the driver's stdout whatever its encoding."""
    line = json.dumps(_ev("assistant.message", 3, content="a\u2028b\u2029c \u2603"), ensure_ascii=False)
    p = _presence(tmp_path, _TURN, raw_tail=line + "\n")
    assert p["state"] == "busy", p


def test_a_sub_agent_turn_end_does_not_settle_the_session(tmp_path: Path) -> None:
    """A nested ``assistant.turn_end`` (``data.agentId``) leaves the parent turn busy;
    only the parent's own turn end settles it."""
    nested = [_ev("tool.execution_start", 3, agentId="sub-1"),
              _ev("assistant.turn_end", 4, turnId="s1", agentId="sub-1")]
    p = _presence(tmp_path / "a", _TURN + nested)
    assert (p["state"], p["last_event"]) == ("busy", "assistant.turn_end")
    p = _presence(tmp_path / "b", _TURN + nested + [_ev("assistant.turn_end", 5, turnId="1")])
    assert p["state"] == "awaiting_input"


def test_a_sub_agent_turn_end_with_an_envelope_agent_id_does_not_settle_the_session(tmp_path: Path) -> None:
    """The CLI writes a sub-agent's ``agentId`` on the event itself, not in ``data``."""
    nested = [{**_ev("tool.execution_start", 3, parentToolCallId="tc-0"), "agentId": "sub-1"},
              {**_ev("assistant.turn_end", 4, turnId="s1", parentToolCallId="tc-0"),
               "agentId": "sub-1"}]
    p = _presence(tmp_path, _TURN + nested)
    assert (p["state"], p["last_event"]) == ("busy", "assistant.turn_end")


def test_a_sub_agent_turn_end_with_only_a_parent_marker_does_not_settle_the_session(tmp_path: Path) -> None:
    nested = [_ev("tool.execution_start", 3, parentToolCallId="tc-0"),
              _ev("assistant.turn_end", 4, turnId="s1", parentToolCallId="tc-0")]
    p = _presence(tmp_path, _TURN + nested)
    assert (p["state"], p["last_event"]) == ("busy", "assistant.turn_end")


def test_the_top_level_json_flag_reaches_presence() -> None:
    """``agent-bridge --json presence <t>`` stays JSON: the subcommand's own ``--json``
    must not overwrite the top-level flag with its default."""
    from agent_bridge import __main__ as m

    parser = m.build_parser()
    assert parser.parse_args(["--json", "presence", "x"]).json is True
    assert parser.parse_args(["presence", "x", "--json"]).json is True
    assert parser.parse_args(["presence", "x"]).json is False


def test_no_presence_bearing_event_is_unknown(tmp_path: Path) -> None:
    p = _presence(tmp_path, [_ev("session.start", 0), _ev("session.model_change", 1)])
    assert p["state"] == "unknown"
    assert p["confidence"] == "scanned"


def test_the_shipped_driver_classifies_the_same_on_a_remote_shell(tmp_path: Path) -> None:
    """The codespace path runs the same driver through bash: its presence matches."""
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if not bash or os.name == "nt":
        pytest.skip("needs a POSIX bash")
    root = str(tmp_path)
    _write_session(root, _ACP, _TURN + [_ev("assistant.turn_end", 3)])
    out = subprocess.run([bash, "-c", ps.build_peek_command(_ACP, session_state_root=root)],
                         capture_output=True, text=True, timeout=60).stdout
    assert ps.parse_peek_result(out)["presence"]["state"] == "awaiting_input"


def test_a_mode_signal_older_than_the_parsed_tail_still_counts(tmp_path: Path) -> None:
    """A long autopilot turn pushes its user.message (with agentMode) out of the parsed
    tail; the mode is still found in the read window, back to the last boundary."""
    root = str(tmp_path)
    tools = [_ev("tool.execution_complete", 10 + i) for i in range(30)]
    _write_session(root, _ACP, [_ev("session.start", 0), _ev("user.message", 1, agentMode="autopilot"),
                                *tools, _ev("assistant.turn_end", 59)])
    p = ps.snapshot_local(_ACP, session_state_root=root, tail_lines=5)["presence"]
    assert (p["state"], p["mode"], p["confidence"]) == ("idle", "autopilot", "scanned")


def test_an_ended_turn_with_no_mode_signal_is_a_heuristic(tmp_path: Path) -> None:
    p = _presence(tmp_path, [_ev("session.start", 0), _ev("assistant.turn_start", 1),
                             _ev("assistant.turn_end", 2)])
    assert (p["state"], p["confidence"]) == ("awaiting_input", "heuristic")


def test_a_permission_request_older_than_the_parsed_tail_still_awaits_input(tmp_path: Path) -> None:
    """Hundreds of events after an unanswered permission request: it still awaits."""
    root = str(tmp_path)
    later = [_ev("tool.execution_complete", 10 + i % 40) for i in range(60)]
    _write_session(root, _ACP, [*_TURN, _ev("permission.requested", 3, requestId="r1"), *later])
    p = ps.snapshot_local(_ACP, session_state_root=root, tail_lines=5)["presence"]
    assert (p["state"], p["pending_permissions"]) == ("awaiting_input", 1)


def test_an_event_name_as_a_payload_value_is_not_that_event(tmp_path: Path) -> None:
    """The mode comes from beyond the parsed tail, past an event whose payload value is
    literally ``session.start``: only an event's own ``type`` is a session boundary."""
    root = str(tmp_path)
    quoting = _ev("session.info", 4, message="session.start")  # a value that is exactly an event name
    _write_session(root, _ACP, [*_TURN, _ev("session.mode_changed", 3, newMode="autopilot"), quoting,
                                _ev("assistant.turn_end", 5)])
    p = ps.snapshot_local(_ACP, session_state_root=root, tail_lines=2)["presence"]
    assert (p["state"], p["mode"]) == ("idle", "autopilot")


def test_a_permission_request_beyond_the_byte_window_still_awaits_input(tmp_path: Path) -> None:
    """A 2.4 MB transcript: an unanswered request near the start, then megabytes of tool
    events. The scan reads back to the session boundary, not a fixed byte tail."""
    root = str(tmp_path)
    filler = [_ev("tool.execution_complete", 10 + i % 40, output="x" * 2000) for i in range(1200)]
    _write_session(root, _ACP, [*_TURN, _ev("permission.requested", 3, requestId="r1",
                                             agentMode="interactive"), *filler])
    assert os.path.getsize(os.path.join(root, _ACP, "events.jsonl")) > 2_000_000
    p = ps.snapshot_local(_ACP, session_state_root=root)["presence"]
    assert (p["state"], p["pending_permissions"], p["mode"]) == ("awaiting_input", 1, "interactive")
    assert p["confidence"] == "scanned"


def test_no_boundary_within_the_scan_cap_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The boundary and an unanswered request lie beyond the scan cap: the events since
    the boundary aren't all known, so presence is unknown rather than a guess."""
    monkeypatch.setenv("AGENT_BRIDGE_PRESENCE_SCAN_CAP", str(64 * 1024))
    root = str(tmp_path)
    filler = [_ev("tool.execution_complete", 10 + i % 40, output="x" * 2000) for i in range(100)]
    _write_session(root, _ACP, [*_TURN, _ev("permission.requested", 3, requestId="r1"), *filler])
    p = ps.snapshot_local(_ACP, session_state_root=root)["presence"]
    assert p["state"] == "unknown" and "no session start or resume" in p["reason"]


def test_a_transcript_without_any_session_boundary_is_unknown(tmp_path: Path) -> None:
    """A small, truncated transcript with no session start or resume: what came before
    is unknown, so presence is too -- whatever the file's size."""
    p = _presence(tmp_path, [_ev("permission.completed", 1, requestId="r0"),
                             _ev("tool.execution_complete", 2)])
    assert p["state"] == "unknown" and "no session start or resume" in p["reason"]


def _usage(tmp_path: Path, events: list[dict[str, Any]]) -> dict[str, Any]:
    root = str(tmp_path)
    _write_session(root, _ACP, events)
    snap = ps.snapshot_local(_ACP, session_state_root=root)
    assert snap["ok"] is True
    return cast(dict[str, Any], snap["usage"])


def test_usage_is_the_newest_report_even_before_a_resume(tmp_path: Path) -> None:
    """Copilot's totals are cumulative over the session's life: a checkpoint written
    before the latest resume is still the answer; a checkpoint carries no tokens."""
    u = _usage(tmp_path, [*_events(resumed=True), _ev("user.message", 9, content="more")])
    assert u["reported"] is True and u["source"] == "checkpoint"
    assert (u["premium_requests"], u["nano_aiu"], u["tokens"]) == (2, 11346730000, None)


def test_usage_at_shutdown_carries_tokens_and_each_figure_is_its_newest_report(tmp_path: Path) -> None:
    """A shutdown that doesn't carry a figure (an unreadable AIU here) leaves the
    newest checkpoint's; a figure nothing reports stays None, never zero."""
    shutdown = {"type": "session.shutdown", "timestamp": "2026-08-14T00:09:00Z", "data": {
        "shutdownType": "routine", "totalPremiumRequests": 7.5, "totalNanoAiu": "lots",
        "tokenDetails": {"input": {"tokenCount": 10}, "output": {"tokenCount": 20},
                         "cache_read": {"tokenCount": 30}}}}
    u = _usage(tmp_path / "a", [*_events(), shutdown])
    assert (u["source"], u["premium_requests"], u["nano_aiu"]) == ("shutdown", 7.5, 11346730000)
    # each figure says where it came from: the AIU is the older checkpoint's, not the shutdown's
    assert u["from"]["premium_requests"] == {"at": "2026-08-14T00:09:00Z", "source": "shutdown"}
    assert u["from"]["nano_aiu"] == {"at": "2026-08-14T00:00:05Z", "source": "checkpoint"}
    from agent_bridge import session_maintenance_cli as cli
    line = cli._usage_line(u)
    assert "as of 2026-08-14 00:09:00, shutdown" in line and "nanoAiu as of 2026-08-14 00:00:05, checkpoint" in line
    assert u["tokens"] == {"input": 10, "output": 20, "cache_read": 30, "cache_write": None}
    only = {"type": "session.usage_checkpoint", "timestamp": "t", "data": {"totalPremiumRequests": 1}}
    u = _usage(tmp_path / "b", [_ev("session.start", 0), only])
    assert (u["premium_requests"], u["nano_aiu"], u["tokens"]) == (1, None, None)


def test_a_session_that_never_reported_usage_is_not_reported_never_zero(tmp_path: Path) -> None:
    u = _usage(tmp_path, [_ev("session.start", 0), _ev("user.message", 1, content="hi")])
    assert u["reported"] is False and "premium_requests" not in u and "no usage" in u["reason"]


def test_usage_cli_rolls_up_only_what_was_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Two sessions reported, one didn't, one can't be found: the totals sum the
    reports and say how many sessions they cover; nothing unreported reads as zero."""
    import argparse

    from agent_bridge import __main__ as core
    from agent_bridge import session_maintenance_cli as cli

    snaps: dict[str, dict[str, Any]] = {
        "a": {"ok": True, "usage": {"reported": True, "premium_requests": 3, "nano_aiu": 10,
                                    "tokens": None, "reported_at": "t", "source": "checkpoint"}},
        "b": {"ok": True, "usage": {"reported": True, "premium_requests": 4.5, "nano_aiu": None,
                                    "tokens": None, "reported_at": "t", "source": "checkpoint"}},
        "c": {"ok": True, "usage": {"reported": False, "reason": "no usage checkpoint"}},
    }

    def peek(args: argparse.Namespace) -> tuple[dict[str, Any], str, str, str, dict[str, Any]]:
        if args.target not in snaps:
            raise SystemExit(1)
        return {}, f"sid-{args.target}", args.target, "acp", snaps[args.target]

    monkeypatch.setattr(cli, "_peek_target", peek)
    out: dict[str, Any] = {}
    monkeypatch.setattr(core, "_json_out", lambda obj: out.update(obj))
    cli._cmd_usage(argparse.Namespace(targets=["a", "b", "c", "gone"], json=True))
    assert out["rollup"]["premium_requests"] == {"value": 7.5, "coverage": "2/4"}
    assert out["rollup"]["nano_aiu"] == {"value": 10, "coverage": "1/4"}
    assert [r["usage"]["reported"] for r in out["sessions"]] == [True, True, False, False]
    parser = core.build_parser()
    assert parser.parse_args(["--json", "usage", "x"]).json is True
    assert parser.parse_args(["usage", "x", "y"]).targets == ["x", "y"]


def test_usage_is_found_beyond_the_presence_scan_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A long stretch with no usage report after the last one must not read as
    'never reported': the usage lookup reads back to the start of the transcript."""
    monkeypatch.setenv("AGENT_BRIDGE_PRESENCE_SCAN_CAP", "4096")
    filler = [_ev("assistant.message", 10 + i % 40, content="x" * 200) for i in range(60)]
    u = _usage(tmp_path, [*_events(), *filler])
    assert u["reported"] is True and u["premium_requests"] == 2


def _set_client(monkeypatch: pytest.MonkeyPatch, **methods: Any) -> None:
    from agent_bridge import __main__ as core

    def get_client(*, ensure: bool) -> SimpleNamespace:
        assert ensure is False
        return SimpleNamespace(**methods)

    monkeypatch.setattr(core, "_get_client", get_client)


def _run_cli(*argv: str) -> None:
    from agent_bridge import __main__ as core

    args = core.build_parser().parse_args(argv)
    args.func(args)


def test_registered_live_session_reads_native_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    _write_session(str(tmp_path / "session-state"), _ACP,
                   [*_events(), _ev("tool.execution_start", 9, toolName="ask_user", toolCallId="call")])
    live = {"session_id": _ACP, "worktree_id": "sample-worktree", "status": "live"}
    _set_client(monkeypatch, get_live_session=lambda sid: live if sid == _ACP else {},
                list_live_sessions=lambda: [live])

    _run_cli("presence", _ACP, "--json")
    presence = json.loads(capsys.readouterr().out)
    assert (presence["session_id"], presence["acp_session_id"]) == (_ACP, None)
    assert presence["observed_at"] is not None
    assert presence["presence"]["state"] == "awaiting_input"
    assert presence["presence"]["reason"] == "an ask_user request is unanswered"

    _run_cli("peek", _ACP[:8], "--json")
    peek = json.loads(capsys.readouterr().out)
    assert peek["acp_session_id"] is peek["snapshot"]["acp_session_id"] is None
    assert peek["snapshot"]["presence"]["state"] == "awaiting_input"
    _run_cli("peek", _ACP)
    assert f"transcript: {_ACP}" in capsys.readouterr().out

    _run_cli("usage", "sample-worktree", "--json")
    usage = json.loads(capsys.readouterr().out)["sessions"][0]
    assert (usage["session_id"], usage["acp_session_id"], usage["usage"]["premium_requests"]) == (_ACP, None, 2)


@pytest.mark.parametrize("mode, durable, transcript_id", [
    ("cli", None, "abcde123-1234"),
    ("cli", _ACP, _ACP),
    ("acp", _ACP, _ACP),
])
def test_bridge_session_reads_native_id_when_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    mode: str, durable: str | None, transcript_id: str,
) -> None:
    sid = "abcde123-1234"
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    _write_session(str(tmp_path / "session-state"), transcript_id, _TURN)
    session = {"session_id": sid, "mode": mode, "acp_session_id": None, "durable_session_id": durable}
    _set_client(monkeypatch, get_session=lambda target: session if target == sid else {})
    _run_cli("presence", sid, "--json")
    presence = json.loads(capsys.readouterr().out)
    assert (presence["presence"]["state"], presence["acp_session_id"]) == ("busy", None)


def test_prefix_deduplicates_both_views_but_rejects_distinct_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    _write_session(str(tmp_path / "session-state"), _ACP, _TURN)
    bridge = {"session_id": "abcd1234-1111", "acp_session_id": _ACP, "durable_session_id": _ACP}
    registered = [{"session_id": _ACP}]
    _set_client(monkeypatch, list_sessions=lambda: [bridge], list_live_sessions=lambda: registered)
    for prefix in (bridge["session_id"][:8], _ACP[:8]):
        _run_cli("presence", prefix, "--json")
        result = json.loads(capsys.readouterr().out)
        assert result["presence"]["state"] == "busy"
        assert result["acp_session_id"] == _ACP

    registered.append({"session_id": "079691b3-0000"})
    for command in ("presence", "peek", "usage"):
        with pytest.raises(SystemExit) as exc:
            _run_cli(command, _ACP[:8], "--json")
        assert exc.value.code == 1
        assert f"[FAIL] ambiguous session prefix '{_ACP[:8]}'" in capsys.readouterr().err
    _run_cli("presence", _ACP, "--json")
    assert json.loads(capsys.readouterr().out)["presence"]["state"] == "busy"


def test_an_unconsulted_transcript_is_not_reported_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    _write_session(str(tmp_path / "session-state"), _ACP, _TURN)
    session = {"session_id": _ACP, "mode": "acp", "durable_session_id": _ACP}
    _set_client(monkeypatch, get_session=lambda _sid: session)
    for command in ("presence", "peek", "usage"):
        _run_cli(command, _ACP, "--json")
        output = json.loads(capsys.readouterr().out)
        result = (output["presence"] if command == "presence" else
                  output["sessions"][0]["usage"] if command == "usage" else output)
        assert "no transcript session id recorded; transcript not consulted" in result["reason"]


@pytest.mark.parametrize("kind", ["container", "ssh", "other", "codespace"])
def test_registered_live_session_respects_remote_venue(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str,
) -> None:
    live = {"session_id": _ACP, "venue": {"kind": kind, "target": "remote", "mux_session_name": "wt-sample"}}
    # The bridge alias lacks venue metadata. The registration still owns routing.
    bridge = {"session_id": "abcd1234-1111", "acp_session_id": _ACP}
    _set_client(monkeypatch, get_session=lambda sid: bridge if sid == bridge["session_id"] else {},
                list_live_sessions=lambda: [live])

    def forbidden(*args: Any, **kwargs: Any) -> NoReturn:
        pytest.fail("a remote live session must never consult a local transcript")

    def remote(target: dict[str, Any], command: str, *, timeout: float) -> str:
        assert tx.target_kind(target) == "codespace"
        assert tx.codespace_name(target) == "remote"
        assert f"/session-state/{_ACP}" in command
        return 'PEEK_JSON:{"ok": true}'

    monkeypatch.setattr(ps, "snapshot_local", forbidden)
    monkeypatch.setattr(tx, "exec_bash_on_target", remote)
    if kind == "codespace":
        _run_cli("peek", "codespace:remote", "--json")
        assert json.loads(capsys.readouterr().out)["snapshot"]["ok"] is True
    else:
        with pytest.raises(SystemExit) as exc:
            _run_cli("peek", bridge["session_id"])
        assert exc.value.code == 1
        assert f"unsupported target transport: '{kind}'" in capsys.readouterr().err


@pytest.mark.parametrize("clear_event", ["abort", "session.idle", "assistant.idle"])
def test_root_cancellation_and_idle_clear_pending_input_for_later_turns(
    tmp_path: Path, clear_event: str,
) -> None:
    ask = _ev("tool.execution_start", 3, toolName="ask_user", toolCallId="call-1")
    req = _ev("user_input.requested", 4, requestId="req-1")
    sub_clear = {**_ev(clear_event, 5), "agentId": "sub-1"}
    assert _presence(tmp_path / "sub", _TURN + [ask, req, sub_clear])["state"] == "awaiting_input"

    cleared = _ev(clear_event, 6)
    next_turn = [_ev("user.message", 7, content="continue"), _ev("assistant.turn_start", 8, turnId="2")]
    p = _presence(tmp_path / "root", _TURN + [ask, req, cleared, *next_turn])
    assert p["state"] == "busy"

    late_complete = _ev("tool.execution_complete", 9, toolCallId="call-1")
    after_shutdown = _presence(
        tmp_path / "shutdown",
        _TURN + [ask, req, cleared, _ev("session.shutdown", 7, shutdownType="routine"), late_complete],
    )
    assert after_shutdown["state"] == "absent"

    after_autopilot_end = _presence(
        tmp_path / "autopilot",
        _TURN + [ask, req, cleared, _ev("session.mode_changed", 7, newMode="autopilot"),
                 _ev("assistant.turn_end", 8), late_complete],
    )
    assert after_autopilot_end["state"] == "idle"


def test_live_registry_lookup_errors_fail_closed_while_404_means_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_bridge.client import BridgeClientError

    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    _write_session(str(tmp_path / "session-state"), _ACP, _TURN)
    bridge = {"session_id": "abcd1234-1111", "acp_session_id": _ACP}

    def fail_500(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise BridgeClientError(500, "live registry unavailable")

    def not_found(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise BridgeClientError(404, "not found")

    def forbidden(*_args: Any, **_kwargs: Any) -> NoReturn:
        pytest.fail("must not read local transcript when live registry lookup fails")

    monkeypatch.setattr(ps, "snapshot_local", forbidden)
    # Bridge alias cannot verify remote venue when live lookup errors.
    _set_client(
        monkeypatch,
        get_session=lambda sid: bridge if sid == bridge["session_id"] else not_found(),
        get_live_session=fail_500,
    )
    for command in ("presence", "peek", "usage"):
        with pytest.raises(SystemExit) as exc:
            _run_cli(command, bridge["session_id"], "--json")
        assert exc.value.code == 1
        assert "peek session lookup error" in capsys.readouterr().err

    # Prefix resolution must not accept a match from incomplete inventory.
    _set_client(
        monkeypatch,
        get_session=not_found,
        get_live_session=not_found,
        list_sessions=lambda: [bridge],
        list_live_sessions=fail_500,
    )
    with pytest.raises(SystemExit) as exc:
        _run_cli("presence", bridge["session_id"][:8], "--json")
    assert exc.value.code == 1
    assert "peek session lookup error" in capsys.readouterr().err

    # 404 from live-registry lookup still represents absence cleanly.
    monkeypatch.undo()
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    _set_client(
        monkeypatch,
        get_session=lambda sid: bridge if sid == bridge["session_id"] else not_found(),
        get_live_session=not_found,
        list_live_sessions=lambda: [],
    )
    _run_cli("presence", bridge["session_id"], "--json")
    assert json.loads(capsys.readouterr().out)["presence"]["state"] == "busy"


def test_worktree_selector_prefers_current_owner_over_ended_bridge_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    old_id = "11111111-1111-1111-1111-111111111111"
    _write_session(str(tmp_path / "session-state"), old_id, _events(shutdown="routine"))
    _write_session(
        str(tmp_path / "session-state"),
        _ACP,
        [*_events(), _ev("tool.execution_start", 9, toolName="ask_user", toolCallId="call-live")],
    )
    ended = {
        "session_id": "ended-bridge-1",
        "acp_session_id": old_id,
        "worktree_id": "wt-mixed",
        "status": "stopped",
    }
    current = {
        "session_id": _ACP,
        "worktree_id": "wt-mixed",
        "status": "live",
    }

    _set_client(
        monkeypatch,
        list_sessions=lambda: [ended],
        list_live_sessions=lambda: [current],
    )
    _run_cli("presence", "wt-mixed", "--json")
    presence = json.loads(capsys.readouterr().out)
    assert (presence["session_id"], presence["presence"]["state"]) == (_ACP, "awaiting_input")

    _run_cli("peek", "wt-mixed", "--json")
    peek = json.loads(capsys.readouterr().out)
    assert peek["session_id"] == _ACP

    _run_cli("usage", "wt-mixed", "--json")
    usage = json.loads(capsys.readouterr().out)["sessions"][0]
    assert usage["session_id"] == _ACP

    # When resolve_bridge identifies a specific active owner, honor it over list order.
    second_active = {
        "session_id": "active-bridge-2",
        "acp_session_id": old_id,
        "worktree_id": "wt-mixed",
        "status": "idle",
    }
    def strict_resolve_bridge(
        handle: str, *, local_only: bool = False, project: str | None = None, all_projects: bool = False,
    ) -> dict[str, Any]:
        if project is None and not all_projects:
            raise ValueError("pass project=... or all_projects=True")
        assert local_only is True and all_projects is True and handle == "wt-mixed"
        return {"bridge": {"registered_session_id": _ACP, "session_id": _ACP}}

    _set_client(
        monkeypatch,
        list_sessions=lambda: [second_active, ended],
        list_live_sessions=lambda: [current],
        resolve_bridge=strict_resolve_bridge,
    )
    _run_cli("presence", "wt-mixed", "--json")
    assert json.loads(capsys.readouterr().out)["session_id"] == _ACP

    # 503 incomplete inventory from resolve_bridge must fail closed rather than fall back.
    from agent_bridge.client import BridgeClientError

    def incomplete_inventory(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise BridgeClientError(503, "bridge_inventory_incomplete")

    _set_client(
        monkeypatch,
        list_sessions=lambda: [second_active, ended],
        list_live_sessions=lambda: [current],
        resolve_bridge=incomplete_inventory,
    )
    with pytest.raises(SystemExit) as exc:
        _run_cli("presence", "wt-mixed", "--json")
    assert exc.value.code == 1
    assert "peek worktree lookup error" in capsys.readouterr().err


def test_peek_prefers_active_live_status_and_canonical_transcript_over_ended_bridge_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """An active headed live registration must never render as ``[ended]`` even when
    a historical/escrow bridge session row with status ``ended`` exists for the same
    target or pre-rollover predecessor ID."""
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    old_id = "22222222-2222-2222-2222-222222222222"
    new_id = "33333333-3333-3333-3333-333333333333"
    _write_session(
        str(tmp_path / "session-state"),
        old_id,
        [_ev("session.start", 0), _ev("user.message", 1, content="stale old prompt"),
         _ev("session.shutdown", 2, shutdownType="routine")],
    )
    _write_session(
        str(tmp_path / "session-state"),
        new_id,
        [
            _ev("session.start", 10),
            _ev("session.usage_record", 11, usage={"model": "gemini-4-neon"}),
            _ev("user.message", 12, content="live post-rollover work"),
            _ev("assistant.message", 13, content="Running live step 16"),
            _ev("assistant.turn_start", 14, turnId="16"),
        ],
    )
    ended_bridge = {
        "session_id": old_id,
        "acp_session_id": old_id,
        "agent_name": "worktree-headed",
        "status": "ended",
    }
    active_live = {
        "session_id": new_id,
        "worktree_id": "wt-live",
        "status": "live",
        "turn_state": "running",
    }
    _set_client(
        monkeypatch,
        get_session=lambda sid: ended_bridge if sid == old_id else {},
        get_live_session=lambda sid: active_live if sid in (old_id, new_id) else {},
        list_live_sessions=lambda: [active_live],
    )

    _run_cli("peek", old_id)
    out = capsys.readouterr().out
    assert "[live]" in out
    assert "[ended]" not in out
    assert "gemini-4-neon" in out
    assert "Running live step 16" in out
    assert "stale old prompt" not in out


def test_peek_overlays_live_represented_stream_over_stale_or_shutdown_disk_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """When on-disk events.jsonl lags behind the live driver-core pushed stream,
    peek consumes the actual build_represented_result_snapshot() kinds
    (assistant_message, tool_started, tool_finished) and merges newer messages,
    tools, and busy presence."""
    from agent_bridge.live_representation import LiveEventStore
    from agent_bridge.result_snapshot import build_represented_result_snapshot

    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    _write_session(
        str(tmp_path / "session-state"),
        _ACP,
        # Stale shutdown without model_change so live assistant.usage must recover model.
        [e for e in _events(shutdown="routine") if e.get("type") != "session.model_change"],
    )
    active_live = {
        "session_id": _ACP,
        "worktree_id": "wt-stream",
        "status": "live",
        "turn_state": "running",
        "last_activity_at": 1798025000.0,
    }
    store = LiveEventStore()
    store.ingest(_ACP, [
        {"type": "user.message", "id": "live-1", "timestamp": 1798024990.0,
         "data": {"content": "Earlier live prompt"}},
        {"type": "assistant.usage", "id": "live-u1", "timestamp": 1798024991.0,
         "data": {"model": "gemini-4-neon", "inputTokens": 100, "outputTokens": 20}},
        {"type": "assistant.message", "id": "live-2", "timestamp": 1798024992.0,
         "data": {"content": "Previous completed turn answer"}},
        {"type": "assistant.turn_end", "id": "live-3", "timestamp": 1798024993.0, "data": {}},
        {"type": "assistant.message", "id": "live-4", "timestamp": 1798024998.0,
         "data": {"content": "Fresh live assistant update from driver-core"}},
        {"type": "tool.execution_start", "id": "live-5", "timestamp": 1798024999.0,
         "data": {"toolCallId": "tc-live-1", "toolName": "powershell", "arguments": {"command": "echo ok"}}},
    ])
    event_log = store.get(_ACP)
    assert event_log is not None
    live_result = build_represented_result_snapshot(
        registration=active_live,
        event_log=event_log,
        requested_ref=_ACP,
        position=None,
    ).model_dump(mode="json")
    assert live_result["state"]["usage_model"] == "gemini-4-neon"

    _set_client(
        monkeypatch,
        get_live_session=lambda sid: active_live if sid == _ACP else {},
        list_live_sessions=lambda: [active_live],
        get_live_result_snapshot=lambda sid, **_kw: live_result if sid == _ACP else {},
    )

    _run_cli("peek", _ACP, "--json")
    peek = json.loads(capsys.readouterr().out)
    snap = peek["snapshot"]
    assert snap["live_stream_merged"] is True
    assert snap["model"] == "gemini-4-neon"
    assert snap["presence"]["state"] == "busy"
    assert snap["usage"]["premium_requests"] == 2  # disk usage retained
    texts = [m["text"] for m in snap["recent_messages"]]
    assert texts[-1] == "Fresh live assistant update from driver-core"
    assert any(t["title"] == "powershell" for t in snap["recent_tool_calls"])


@pytest.mark.parametrize(("current", "expected"), [("busy", "busy"), ("input_required", "awaiting_input")])
def test_merge_live_snapshot_uses_exact_mux_state_over_the_idle_tail(current: str, expected: str) -> None:
    disk = {
        "ok": True,
        "presence": {"state": "idle", "mode": "autopilot", "last_event_at": "2026-10-06T00:01:00Z"},
    }
    registration = {
        "turn_state": current, "turn_state_source": "mux", "last_activity_at": "2026-10-06T00:01:01Z",
    }
    observed = ps.merge_live_represented_snapshot(
        disk, {"state": {"at_rest": True, "session_status": "idle"}}, live_registration=registration,
    )
    assert observed["presence"]["state"] == expected


@pytest.mark.parametrize(("source", "older", "disk_state", "expected"), [
    ("mux", False, "idle", "busy"),
    ("mux", False, "awaiting_input", "awaiting_input"),
    ("mux", True, "idle", "idle"),
    ("registry", False, "idle", "idle"),
])
def test_peek_only_exact_same_instant_activity_overrides_idle(
    source: str, older: bool, disk_state: str, expected: str,
) -> None:
    disk = {
        "ok": True,
        "presence": {"state": disk_state, "mode": "autopilot", "last_event_at": "2026-10-06T00:01:00Z"},
    }
    registration = {
        "turn_state": "busy", "turn_state_source": source,
        "last_activity_at": "2026-10-06T00:00:59Z" if older else "2026-10-06T00:01:00Z",
    }
    result: dict[str, Any] = {"state": {"at_rest": True}}
    if older:
        result["incremental"] = {"items": [{"kind": "assistant_message", "summary": "Older turn",
                                           "timestamp": "2026-10-06T00:01:01Z"}]}
    observed = ps.merge_live_represented_snapshot(disk, result, live_registration=registration)
    assert observed["presence"]["state"] == expected


def test_merge_live_snapshot_orders_chronologically_and_respects_unset_or_settled_state() -> None:
    """Older live latest_result never displaces a newer disk prompt; unset turn_state
    never invents busy presence; and newer live settlement clears stale disk busy
    while preserving interactive vs autopilot mode semantics."""
    from agent_bridge.events import EventLog
    from agent_bridge.result_snapshot import build_represented_result_snapshot

    # 1. Older latest_result (T=100) must sort BEFORE newer disk user prompt (T=200).
    disk_snap: dict[str, Any] = {
        "ok": True,
        "last_activity_at": "2026-10-06T00:03:20Z",
        "recent_messages": [
            {"role": "user", "at": "2026-10-06T00:03:20Z", "text": "Current new prompt"},
        ],
        "recent_tool_calls": [],
        "presence": {
            "state": "idle", "confidence": "scanned", "reason": "ended",
            "last_event": "assistant.turn_end", "last_event_at": "2026-10-06T00:03:00Z",
            "mode": "autopilot", "pending_permissions": 0,
        },
    }
    unset_reg = {"session_id": _ACP, "status": "live", "turn_state": None}
    empty_log = EventLog()
    unset_payload = build_represented_result_snapshot(
        registration=unset_reg, event_log=empty_log, requested_ref=_ACP, position=None,
    ).model_dump(mode="json")
    unset_payload["latest_result"] = {
        "availability": "available",
        "value": {
            "text": "Previous completed turn answer",
            "started_at": "2026-10-06T00:01:30Z",
            "completed_at": "2026-10-06T00:01:40Z",
        },
    }
    merged_unset = ps.merge_live_represented_snapshot(
        disk_snap, unset_payload, live_registration=unset_reg, recent_messages=8,
    )
    assert [m["text"] for m in merged_unset["recent_messages"]] == [
        "Previous completed turn answer",
        "Current new prompt",
    ]
    merged_one = ps.merge_live_represented_snapshot(
        disk_snap, unset_payload, live_registration=unset_reg, recent_messages=1,
    )
    assert [m["text"] for m in merged_one["recent_messages"]] == ["Current new prompt"]
    # Messages sharing a 130-char prefix but differing afterward must not collapse.
    shared_prefix = "Step progress update with shared diagnostic header: " + ("x" * 90) + " "
    prefix_disk = {
        **disk_snap,
        "recent_messages": [
            {"role": "assistant", "at": "2026-10-06T00:01:00Z", "text": shared_prefix + "part-1"},
        ],
    }
    prefix_payload = {
        "state": {"at_rest": False},
        "incremental": {
            "items": [{
                "kind": "assistant_message",
                "summary": shared_prefix + "part-2",
                "timestamp": 1791245160.0,
            }],
        },
    }
    merged_prefix = ps.merge_live_represented_snapshot(
        prefix_disk, prefix_payload, live_registration=unset_reg, recent_messages=1,
    )
    assert merged_prefix["recent_messages"][0]["text"].endswith("part-2")
    # Unset turn_state with no active tool must NOT overwrite disk idle with busy.
    assert merged_unset["presence"]["state"] == "idle"

    # 2. Newer live settlement clears stale disk busy/awaiting_input, honoring mode.
    for mode, expected_state in (("autopilot", "idle"), ("interactive", "awaiting_input")):
        stale_busy: dict[str, Any] = {
            "ok": True,
            "last_activity_at": "2026-10-06T00:01:00Z",
            "recent_messages": [],
            "recent_tool_calls": [],
            "presence": {
                "state": "busy", "confidence": "scanned", "reason": "mid-turn",
                "last_event": "tool.execution_start", "last_event_at": "2026-10-06T00:01:00Z",
                "mode": mode, "pending_permissions": 0,
            },
        }
        settled_reg = {
            "session_id": _ACP,
            "status": "live",
            "turn_state": "idle",
            "last_activity_at": 1791245100.0,         # 2026-10-06T00:05:00Z
            "last_turn_completed_at": 1791245100.0,   # strictly newer than disk 00:01:00Z
        }
        settled_payload = build_represented_result_snapshot(
            registration=settled_reg, event_log=empty_log, requested_ref=_ACP, position=None,
        ).model_dump(mode="json")
        merged_settled = ps.merge_live_represented_snapshot(
            stale_busy, settled_payload, live_registration=settled_reg,
        )
        assert merged_settled["presence"]["state"] == expected_state
        assert merged_settled["presence"]["mode"] == mode


def test_snapshot_local_recovers_model_and_messages_past_hook_and_tool_flood(
    tmp_path: Path,
) -> None:
    """When heavy hook/tool traffic pushes model_change and user/assistant messages
    out of the last tail_lines, snapshot_local still surfaces model and recent messages."""
    root = str(tmp_path)
    events: list[dict[str, Any]] = [
        _ev("session.start", 0),
        _ev("session.model_change", 1, newModel="claude-opus-5.6"),
        _ev("user.message", 2, content="Investigate the regression"),
        _ev("assistant.message", 3, content="Running deep trace"),
        *[_ev("hook.start", 4 + (i % 50)) for i in range(60)],
        *[_ev("hook.end", 4 + (i % 50)) for i in range(60)],
        _ev("session.usage_record", 55, usage={"model": "gemini-4-neon"}),
        _ev("assistant.turn_start", 56, turnId="17"),
    ]
    _write_session(root, _ACP, events)
    snap = ps.snapshot_local(_ACP, session_state_root=root, tail_lines=20, recent_messages=4)
    assert snap["ok"] is True
    assert snap["model"] == "gemini-4-neon"
    texts = [m["text"] for m in snap["recent_messages"]]
    assert texts == ["Investigate the regression", "Running deep trace"]

