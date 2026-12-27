"""Private IPC refusals do not retain failed parser or loop-owner diagnostics."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from zdd.private_protocol import MAX_FRAME_BYTES, Deadline, PrivateIPCError, Refusal

from agent_bridge.session_host.private_attachment import PrivateAttachment, _owning_loop
from agent_bridge.session_host.private_receipt import decode_host_receipt


def test_private_attachment_refuses_an_absent_running_loop_without_context() -> None:
    try:
        raise RuntimeError("synthetic caller diagnostic")
    except RuntimeError:
        with pytest.raises(PrivateIPCError) as rejected:
            _owning_loop()
        _assert_unchained(rejected.value, Refusal.AUTHORITY)


def test_private_receipt_validation_does_not_retain_parser_context() -> None:
    try:
        raise RuntimeError("synthetic caller diagnostic")
    except RuntimeError:
        with pytest.raises(PrivateIPCError) as rejected:
            decode_host_receipt({"session_id": "fixture-observation"})
        _assert_unchained(rejected.value, Refusal.AUTHORITY)


def test_private_receipt_size_guard_drops_the_caller_context() -> None:
    try:
        raise RuntimeError("synthetic caller diagnostic")
    except RuntimeError:
        with pytest.raises(PrivateIPCError) as rejected:
            decode_host_receipt({"session_id": "x" * MAX_FRAME_BYTES})
        _assert_unchained(rejected.value, Refusal.SIZE)


@pytest.mark.asyncio
async def test_suspended_ticket_refusal_drops_the_caller_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attachment = object.__new__(PrivateAttachment)
    monkeypatch.setattr(attachment, "_check", lambda: None)
    monkeypatch.setattr(
        attachment, "_stage", SimpleNamespace(front=None, deadline=Deadline(2)),
        raising=False,
    )
    reader = asyncio.StreamReader()
    asyncio.get_running_loop().call_soon(reader.feed_eof)

    try:
        raise RuntimeError("synthetic caller diagnostic")
    except RuntimeError:
        with pytest.raises(PrivateIPCError) as rejected:
            await attachment.read_ticket(reader)
        _assert_unchained(rejected.value, Refusal.PROTOCOL)


def _assert_unchained(error: PrivateIPCError, reason: Refusal) -> None:
    assert error.reason is reason
    assert error.__context__ is None
    assert error.__cause__ is None
