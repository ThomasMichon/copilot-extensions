from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from zdd.diagnostics import process_start_time

from agent_dispatch import cutover_process, windows_coordinator_owner as owner


@pytest.mark.parametrize("authorized", [True, False])
def test_source_candidate_needs_same_token_before_accepting_health(
    monkeypatch: pytest.MonkeyPatch, authorized: bool,
) -> None:
    monkeypatch.setattr(owner, "is_windows", lambda: True)
    monkeypatch.setattr(owner, "_same_process_token", lambda pid, birth: (
        authorized and (pid, birth) == (11, "101")
    ))
    monkeypatch.setattr(cutover_process, "process_start_time", {10: "100", 11: "101"}.get)
    monkeypatch.setattr(cutover_process, "verified_pair", lambda *_: {10: "100", 11: "101"})
    handle = cutover_process.CoordinatorProcess(SimpleNamespace(pid=10), require_same_token=True)

    assert handle.accept_health({"slot": {"pid": 11}}) is authorized
    assert handle.pid == (11 if authorized else 10)


@pytest.mark.skipif(os.name != "nt", reason="native Windows token API")
def test_windows_owner_requires_live_exact_process_identity() -> None:
    pid = os.getpid()
    birth = process_start_time(pid)
    assert birth
    owner.require_same_owner(pid, birth, successor=True)
    with pytest.raises(owner.CoordinatorTokenContextError, match="process identity changed"):
        owner.require_same_owner(pid, str(int(birth) + 1), successor=True)
