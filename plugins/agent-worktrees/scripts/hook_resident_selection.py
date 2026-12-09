"""Select proven resident hooks without suppressing their command fallbacks."""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys

_EVENT = re.compile(r'\{"sessionId":"([A-Za-z0-9][A-Za-z0-9._-]{0,127})"')
_PROOF = re.compile(
    r'\{"schema":"agent-worktrees\.resident-handover","version":1,"sessionId":"([^"]*)",'
    r'"pid":([1-9][0-9]{0,9}),"start":"([0-9]{1,20})","pre":(true|false),"post":(true|false)\}'
)


def proven(kind: str, raw: str) -> bool:
    """Whether the extension's resident hook proves it serves this event kind.

    The proof is written by extensions/agent-worktrees/resident-handover.mjs. Linux
    and Windows confirm the writer's process start here; any doubt means this entry
    evaluates the event itself.
    """
    if not sys.platform.startswith("linux") and sys.platform != "win32":
        return False
    try:
        event = _EVENT.match(raw)
        if event is None:
            return False
        session = event.group(1)
        configured = os.environ.get("COPILOT_HOME", "").strip()
        base = Path(configured) if configured and os.path.isabs(configured) else Path.home() / ".copilot"
        path = base / "session-state" / session / "agent-worktrees-resident.json"
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as handle:
            data = handle.read(1025)
        proof = _PROOF.fullmatch(data.decode("utf-8")) if len(data) <= 1024 else None
        if proof is None or proof.group(1) != session:
            return False
        if proof.group(4 if kind == "preToolUse" else 5) != "true" or int(proof.group(2)) > 2**31 - 1:
            return False
        if sys.platform == "win32":
            return _windows_start(int(proof.group(2))) == proof.group(3)
        stat = Path(f"/proc/{proof.group(2)}/stat").read_bytes()
        fields = stat[stat.rindex(b") ") + 2:].split(b" ")
        return len(fields) > 19 and fields[0] not in (b"Z", b"X", b"x") and fields[19] == proof.group(3).encode()
    except (OSError, ValueError, RuntimeError, AttributeError):
        return False


def _windows_start(pid: int) -> str | None:
    """Creation FILETIME of a still-running process, as .NET's StartTime reports it."""
    import ctypes
    from ctypes import wintypes

    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    handle = kernel32.OpenProcess(0x1000 | 0x100000, False, pid)
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        # WAIT_TIMEOUT means the process has not exited.
        if kernel32.WaitForSingleObject(handle, 0) != 0x102:
            return None
        if not kernel32.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
            return None
        return str(times[0].dwHighDateTime << 32 | times[0].dwLowDateTime)
    finally:
        kernel32.CloseHandle(handle)


def should_yield(kind: str, arguments: list[str], raw: str) -> bool:
    """Yield only selected events, never the resident's own fallback calls."""
    selected = (
        (kind == "preToolUse" and "--require-policy" not in arguments
         and os.environ.get("AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION") == "resident")
        or (kind == "postToolUse" and "--local-fallback" not in arguments
            and os.environ.get("AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION") == "resident"
            and not os.environ.get("COPILOT_EXTENSIONS_CONTEXT"))
    )
    return selected and proven(kind, raw)
