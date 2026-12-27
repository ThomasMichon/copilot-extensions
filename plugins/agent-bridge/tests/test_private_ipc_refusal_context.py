"""Private IPC refusals do not retain failed parser or loop-owner diagnostics."""

from __future__ import annotations

import pytest
from zdd.private_protocol import PrivateIPCError, Refusal

from agent_bridge.session_host.private_attachment import _owning_loop
from agent_bridge.session_host.private_receipt import decode_host_receipt


def test_private_attachment_refuses_an_absent_running_loop_without_context() -> None:
    with pytest.raises(PrivateIPCError) as rejected:
        _owning_loop()
    assert rejected.value.reason is Refusal.AUTHORITY
    assert rejected.value.__context__ is None
    assert rejected.value.__cause__ is None


def test_private_receipt_validation_does_not_retain_parser_context() -> None:
    with pytest.raises(PrivateIPCError) as rejected:
        decode_host_receipt({"session_id": "fixture-observation"})
    assert rejected.value.reason is Refusal.AUTHORITY
    assert rejected.value.__context__ is None
    assert rejected.value.__cause__ is None
