"""Strictly typed unit tests for bounded live remote-session ramp-up."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import agent_logger.segmenter.ramp_up as ramp_up
import pytest
from agent_logger.segmenter.live_ramp_up import (
    build_live_digest,
    format_live_output,
)


def _make_session(state_root: Path, session_id: str, cwd: str) -> Path:
    d = state_root / session_id
    d.mkdir(parents=True)
    ws = [
        f"id: {session_id}",
        f"cwd: {cwd}",
        f"git_root: {cwd}",
        "branch: worktree/test",
        "name: Live Test",
        "created_at: 2026-01-01T00:00:00.000Z",
        "updated_at: 2026-01-02T00:00:00.000Z",
    ]
    (d / "workspace.yaml").write_text("\n".join(ws) + "\n", encoding="utf-8")
    return d


def _point_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> Path:
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    state_root = home / ".copilot" / "session-state"
    state_root.mkdir(parents=True)
    return state_root


def test_remote_session_live_delegates_over_ssh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ramp_up, "detect_machine", lambda: "current-host")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ramp-up-session",
            "--machine",
            "remote-host",
            "--session",
            "11111111-2222-3333-4444-555555555555",
            "--live",
            "--since",
            "line:12",
            "--max-chars",
            "2048",
            "--json",
        ],
    )
    calls: list[tuple[str, str | None, list[str]]] = []

    def delegate(machine: str, ref: str | None, passthrough: list[str]) -> int:
        calls.append((machine, ref, passthrough))
        return 0

    monkeypatch.setattr(ramp_up, "_delegate_remote", delegate)
    with pytest.raises(SystemExit) as result:
        ramp_up.main()
    assert result.value.code == 0
    assert calls == [
        (
            "remote-host",
            None,
            [
                "--session",
                "11111111-2222-3333-4444-555555555555",
                "--live",
                "--since",
                "line:12",
                "--max-chars",
                "2048",
                "--json",
            ],
        )
    ]


def test_redacts_structured_prompt_fields_and_correlates_elicitation(
    tmp_path: Path,
) -> None:
    session_dir = _make_session(tmp_path, "live-redact", str(tmp_path / "wt"))
    fake_secret = "ghp_" + "A" * 36
    events = [
        {
            "type": "assistant.message",
            "timestamp": "2026-01-02T00:01:00Z",
            "data": {
                "content": "Need confirmation.",
                "toolRequests": [
                    {
                        "name": "ask_user",
                        "toolCallId": "tool-ask-1",
                        "arguments": {
                            "message": f"Confirm token {fake_secret}",
                            "requestedSchema": {
                                "properties": {
                                    "tok": {
                                        "title": f"Token {fake_secret}",
                                        "type": "string",
                                        "enum": [fake_secret, "safe"],
                                        "default": fake_secret,
                                    }
                                }
                            },
                        },
                    }
                ],
            },
        },
        {
            "type": "elicitation.requested",
            "timestamp": "2026-01-02T00:01:01Z",
            "data": {
                "requestId": "req-elicit-1",
                "toolCallId": "tool-ask-1",
                "message": f"Confirm token {fake_secret}",
            },
        },
    ]
    (session_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )

    digest = build_live_digest(session_dir, machine="host-a", max_chars=4096)
    # Single correlated prompt (no duplicate between tool_call_id & request_id)
    assert len(digest["pending_input"]) == 1
    rendered = format_live_output(digest, as_json=True)
    assert fake_secret not in rendered
    assert len(rendered) <= 4096

    # Completing elicitation clears the correlated prompt completely
    events.append(
        {
            "type": "elicitation.completed",
            "timestamp": "2026-01-02T00:02:00Z",
            "data": {"requestId": "req-elicit-1"},
        }
    )
    (session_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    digest2 = build_live_digest(session_dir, machine="host-a", max_chars=4096)
    assert digest2["pending_input"] == []


def test_preserves_post_cursor_tool_completion_and_normalized_timestamps(
    tmp_path: Path,
) -> None:
    session_dir = _make_session(tmp_path, "live-inc", str(tmp_path / "wt"))
    events = [
        {
            "type": "assistant.message",
            "timestamp": "2026-01-02T00:00:00Z",
            "data": {
                "content": "Starting build",
                "toolRequests": [
                    {"name": "run_build", "toolCallId": "call-build-1", "arguments": {}}
                ],
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-01-02T00:00:00.500Z",
            "data": {
                "toolCallId": "call-build-1",
                "success": False,
                "result": {"content": "build failed on owner/repo#77"},
            },
        },
    ]
    (session_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )

    # Fractional-second timestamp after 00:00:00Z must NOT be dropped, and
    # completion whose request preceded the cursor must be preserved.
    digest = build_live_digest(
        session_dir,
        machine="host-a",
        since="2026-01-02T00:00:00Z",
        max_chars=4096,
    )
    assert len(digest["turns"]) == 1
    assert digest["turns"][0]["tools"][0]["tool"] == "run_build"
    assert digest["turns"][0]["tools"][0]["success"] is False
    assert "owner/repo#77" in digest["active_prs"]


def test_journal_rotation_preserves_logical_cursor_and_output_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    state_root = _point_home(monkeypatch, tmp_path / "home")
    session_dir = _make_session(state_root, "live-rot", str(tmp_path / "wt"))

    # Earlier rotated segment events.1.jsonl
    seg1 = [
        {"type": "user.message", "timestamp": "2026-01-02T00:01:00Z", "data": {"content": "turn 1"}},
        {"type": "assistant.message", "timestamp": "2026-01-02T00:01:05Z", "data": {"content": "reply 1"}},
    ]
    (session_dir / "events.1.jsonl").write_text(
        "\n".join(json.dumps(e) for e in seg1) + "\n", encoding="utf-8"
    )
    # Head segment starts with session.journal_link + checkpoint copy + new turn
    head = [
        {"type": "session.journal_link", "timestamp": "2026-01-02T00:02:00Z", "data": {"previousFile": "events.1.jsonl"}},
        {"type": "user.message", "checkpoint": True, "timestamp": "2026-01-02T00:01:00Z", "data": {"content": "turn 1"}},
        {"type": "user.message", "timestamp": "2026-01-02T00:03:00Z", "data": {"content": "turn 2 after rotate"}},
    ]
    (session_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in head) + "\n", encoding="utf-8"
    )

    monkeypatch.setattr(ramp_up, "detect_machine", lambda: "current-host")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ramp-up-session",
            "--session",
            "live-rot",
            "--live",
            "--since",
            "line:2",
            "--max-chars",
            "2048",
            "--json",
        ],
    )
    ramp_up.main()
    raw_out = capfd.readouterr().out
    assert len(raw_out.rstrip("\n")) <= 2048
    parsed = json.loads(raw_out)
    assert parsed["cursor"] == "line:3"
    assert parsed["cursor_reset"] is False
    assert [t["user"] for t in parsed["turns"]] == ["turn 2 after rotate"]

    # Budget too small for required envelope raises ValueError
    huge = build_live_digest(session_dir, machine="host-a", max_chars=256)
    with pytest.raises(ValueError, match="exceed --max-chars"):
        format_live_output(huge, as_json=True)
