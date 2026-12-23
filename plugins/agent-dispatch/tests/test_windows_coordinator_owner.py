from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from types import SimpleNamespace

import pytest
from zdd.diagnostics import process_start_time

from agent_dispatch import cutover_process, windows_coordinator_owner as owner


@pytest.mark.parametrize(("incumbent", "matches"), [
    ((b"user-a", False), True),
    ((b"user-b", False), False),
    ((b"user-a", True), False),
])
def test_native_context_requires_both_same_user_and_elevation(
    monkeypatch: pytest.MonkeyPatch, incumbent: tuple[bytes, bool], matches: bool,
) -> None:
    closed: list[int] = []
    kernel = SimpleNamespace(
        OpenProcess=lambda *_: 17, GetCurrentProcess=lambda: 18,
        WaitForSingleObject=lambda *_: 258, CloseHandle=closed.append,
    )
    monkeypatch.setattr(owner, "_kernel", lambda: (kernel, None))
    monkeypatch.setattr(owner, "_birth", lambda *_: "100")
    monkeypatch.setattr(owner, "_token", lambda handle, *_: {
        17: incumbent, 18: (b"user-a", False),
    }[handle])
    monkeypatch.setattr(owner, "is_windows", lambda: True)

    if matches:
        owner.require_same_owner(42, "100")
    else:
        with pytest.raises(owner.CoordinatorTokenContextError, match="user or elevation differs"):
            owner.require_same_owner(42, "100")
    assert closed == [17]


@pytest.mark.parametrize(("observed_birth", "exit_code", "refused"), [
    ("101", 259, False), ("100", 0, False), ("100", 259, True),
])
def test_query_only_handle_never_authorizes_control_of_matching_live_owner(
    monkeypatch: pytest.MonkeyPatch, observed_birth: str, exit_code: int, refused: bool,
) -> None:
    access: list[int] = []
    closed: list[int] = []

    def open_process(rights: int, _inherit: bool, pid: int) -> int:
        assert pid == 42
        access.append(rights)
        return 17 if rights == 0x1000 else 0

    def get_exit(handle: int, output: ctypes.c_void_p) -> bool:
        assert handle == 17
        ctypes.cast(output, ctypes.POINTER(wintypes.DWORD)).contents.value = exit_code
        return True

    kernel = SimpleNamespace(
        OpenProcess=open_process, CloseHandle=closed.append, GetExitCodeProcess=get_exit,
    )
    win = SimpleNamespace(
        byref=ctypes.byref, get_last_error=lambda: 5, WinError=lambda code: PermissionError(code),
    )
    monkeypatch.setattr(owner, "ctypes", win)
    monkeypatch.setattr(owner, "_kernel", lambda: (kernel, None))
    monkeypatch.setattr(owner, "_birth", lambda *_: observed_birth)
    monkeypatch.setattr(owner, "is_windows", lambda: True)

    if refused:
        with pytest.raises(owner.CoordinatorTokenContextError, match="token-context refusal"):
            owner.require_same_owner(42, "100")
    else:
        owner.require_same_owner(42, "100")
    assert access == [0x00101001, 0x1000]
    assert closed == [17]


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
