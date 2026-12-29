"""Losing a response never proves an operation did not take effect."""

from __future__ import annotations

import argparse
import errno
import os

import pytest

from agent_worktrees import config, output, owned_worktree, session_tail, worktree_allocation_cli
from agent_worktrees import sessions, worktree_allocation_receiver


@pytest.mark.parametrize("accepted", [0, 5])
def test_receiving_allocation_stdout_failure_preserves_uncertain_result(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], accepted: int,
) -> None:
    request = {"request_id": "fixture"}
    result = {"status": "allocated", "request_id": "fixture"}
    encoded = owned_worktree.wire_json(result).encode("utf-8")
    effects: list[object] = []
    writes: list[bytes] = []

    def receive(operation: str, payload: object, _config: object) -> dict[str, str]:
        assert operation == "create"
        effects.append(payload)
        return result

    def write(fd: int, data: bytes) -> int:
        assert fd == 1 and effects == [request]
        writes.append(data)
        if accepted and len(writes) == 1:
            return accepted
        raise OSError(errno.EPIPE, "synthetic closed pipe")

    monkeypatch.setattr(worktree_allocation_cli, "read_input", lambda _name: request)
    monkeypatch.setattr(config, "load_config", lambda: None)
    monkeypatch.setattr(worktree_allocation_receiver, "receive", receive)
    monkeypatch.setattr(os, "write", write)
    with pytest.raises(SystemExit) as error:
        worktree_allocation_cli.cmd_worktree_allocation_receive(argparse.Namespace(operation="create"))
    assert error.value.code == 1 and effects == [request]
    assert writes == ([encoded, encoded[accepted:]] if accepted else [encoded])
    captured = capfd.readouterr()
    assert captured.out == ""
    assert f"after {accepted} of {len(encoded)} bytes" in captured.err
    assert ("emitted output is incomplete" in captured.err) is bool(accepted)
    assert "operation may already have taken effect" in captured.err
    assert "reconcile the original result or receipt before any retry" in captured.err


def test_read_only_transcript_stdout_failure_can_retry_directly(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sessions, "read_session_transcript", lambda _sid, **_kw: [])

    def write(_fd: int, _data: bytes) -> int:
        raise OSError(errno.EPIPE, "synthetic closed pipe")

    monkeypatch.setattr(os, "write", write)
    with pytest.raises(SystemExit) as error:
        session_tail.run_session_transcript(argparse.Namespace(session_id="fixture", tail=1))
    assert error.value.code == 1
    captured = capfd.readouterr()
    assert captured.out == ""
    total = len(output.json_output_text({"session_id": "fixture", "events": []}).encode("utf-8"))
    assert f"after 0 of {total} bytes" in captured.err
    assert "Retry this read-only command in a fresh terminal." in captured.err
    assert "receipt" not in captured.err
