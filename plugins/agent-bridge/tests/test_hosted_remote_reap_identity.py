"""A far-side reap signals only the launch its record names.

The far-side retirement script (``session_host.verified_reap``) is exercised
here for real against local processes laid out the way a far-side Host and its
child are (the child in the Host's process group, an authority file naming
both with the kernel boot id and each start time). It must signal on a full
identity match, refuse a reused pid or changed authority without signalling,
re-verify before SIGKILL, and treat unreadable evidence as pending, never as
an exit. The bridge's ``_remote_reap`` (stop and resync) must send that script
with the record's authority and retain the record when it is not confirmed.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_procutil import no_window_flags

from agent_bridge.session_host.verified_reap import (
    reap_confirmed,
    verified_reap_command,
    verified_reap_script,
)

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not Path("/proc/sys/kernel/random/boot_id").exists(),
    reason="the far-side reap reads Linux /proc identity",
)

_HOST = """
import json, signal, subprocess, sys, time
path, rewrite_on_term = sys.argv[1], sys.argv[2] != "0"
def rewrite(*_):
    with open(path, encoding="utf-8") as handle:
        state = json.load(handle)
    state["nonce"] = "replacement-launch"
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    if sys.argv[2] == "exit":
        sys.exit(0)
if rewrite_on_term:
    signal.signal(signal.SIGTERM, rewrite)
child = subprocess.Popen(["sleep", "60"])
print(child.pid, flush=True)
while True:
    time.sleep(0.1)
"""


def _stat(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return raw[raw.rfind(")") + 2:].split()


def _ticks(pid: int) -> str:
    fields = _stat(pid)
    assert fields is not None
    return fields[19]


def _boot() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()


def _alive(pid: int) -> bool:
    fields = _stat(pid)
    return fields is not None and fields[0] not in ("Z", "X")


class _Launch:
    """A Host-shaped process group (Host plus child) and its far-side authority."""

    def __init__(
        self, tmp_path: Path, *, rewrite_on_term: bool = False, exit_on_term: bool = False,
    ) -> None:
        self.state = tmp_path / "host-s1.json"
        mode = "exit" if exit_on_term else "1" if rewrite_on_term else "0"
        self.host = subprocess.Popen(
            [sys.executable, "-c", _HOST, str(self.state), mode],
            start_new_session=True, stdout=subprocess.PIPE, text=True,
            creationflags=no_window_flags(),
        )
        assert self.host.stdout is not None
        self.child = int(self.host.stdout.readline())
        self.authority: dict[str, Any] = {
            "session_id": "s1", "nonce": "this-launch",
            "host_pid": self.host.pid, "child_pid": self.child,
            "boot_id": _boot(),
            "host_start_ticks": _ticks(self.host.pid),
            "child_start_ticks": _ticks(self.child),
            "state": "running",
        }
        self.write()

    def write(self, **changes: Any) -> None:
        self.state.write_text(json.dumps({**self.authority, **changes}), encoding="utf-8")

    @property
    def pids(self) -> tuple[int, int]:
        return self.host.pid, self.child

    def running(self) -> bool:
        return _alive(self.host.pid) and _alive(self.child)

    def reap(self, *, state_path: str | None = None, nonce: str | None = "this-launch",
             pids: tuple[int, int] | None = None,
             unlink_state: bool = False) -> subprocess.CompletedProcess[str]:
        script = verified_reap_script(
            str(self.state) if state_path is None else state_path, "s1",
            expected_nonce=nonce, expected_pids=self.pids if pids is None else pids,
            unlink_state=unlink_state,
        )
        return subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, timeout=30,
            creationflags=no_window_flags(),
        )

    def stop(self) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if sys.platform == "win32":
                self.host.kill()
            else:
                os.killpg(self.host.pid, signal.SIGKILL)
        self.host.wait(timeout=10)
        if self.host.stdout is not None:
            self.host.stdout.close()


@pytest.fixture
def launch(tmp_path: Path) -> Iterator[_Launch]:
    started = _Launch(tmp_path)
    try:
        yield started
    finally:
        started.stop()


@linux_only
def test_matching_identity_is_signalled_and_confirmed(launch: _Launch) -> None:
    result = launch.reap()

    assert (result.returncode, result.stdout.strip()) == (0, "__REAPED__")
    assert not _alive(launch.host.pid) and not _alive(launch.child)
    assert launch.state.exists()  # stop/resync keep the far-side file; reaping again is idempotent
    assert reap_confirmed(result.returncode, result.stdout, accept_absent=False)


@linux_only
@pytest.mark.parametrize(("field", "code"), [("host_start_ticks", 46), ("child_start_ticks", 47)])
def test_reused_pid_is_never_signalled(launch: _Launch, field: str, code: int) -> None:
    launch.write(**{field: "1"})  # the recorded pid now names a different process

    result = launch.reap()

    assert result.returncode == code and "__REAPED__" not in result.stdout
    assert launch.running()


@linux_only
@pytest.mark.parametrize("change", [
    {"nonce": "another-launch"}, {"session_id": "s2"}, {"child_pid": 1},
])
def test_authority_for_another_launch_is_never_signalled(
    launch: _Launch, change: dict[str, Any],
) -> None:
    launch.write(**change)

    assert launch.reap().returncode == 43
    assert launch.running()


@linux_only
@pytest.mark.parametrize("case", ["empty-ticks", "empty-boot", "unreadable-authority", "corrupt"])
def test_inconclusive_evidence_is_pending_not_exited(launch: _Launch, case: str) -> None:
    if case == "empty-ticks":
        launch.write(child_start_ticks="")
    elif case == "empty-boot":
        launch.write(boot_id="")
    elif case == "corrupt":
        launch.state.write_text("{", encoding="utf-8")
    state_path = str(launch.state.parent) if case == "unreadable-authority" else None

    result = launch.reap(state_path=state_path)

    assert result.returncode == 49 and "__REAPED__" not in result.stdout
    assert launch.running()


@linux_only
def test_a_new_boot_confirms_without_signalling(launch: _Launch) -> None:
    launch.write(boot_id="00000000-0000-0000-0000-000000000000")

    result = launch.reap()

    assert (result.returncode, result.stdout.strip()) == (0, "__REAPED__")
    assert launch.running()  # nothing was signalled


@linux_only
def test_authority_is_reverified_before_sigkill(tmp_path: Path) -> None:
    launch = _Launch(tmp_path, rewrite_on_term=True)
    try:
        result = launch.reap()

        # SIGTERM reached the verified group; the Host survived it and its
        # authority then named another launch, so SIGKILL was withheld.
        assert result.returncode == 43 and "__REAPED__" not in result.stdout
        assert not _alive(launch.child)
        assert _alive(launch.host.pid)
        assert json.loads(launch.state.read_text(encoding="utf-8"))["nonce"] == "replacement-launch"
    finally:
        launch.stop()


_OWNER_CHILD = """
import signal, subprocess, sys, time
layout = sys.argv[1]
grandchild = (
    "import signal, sys, time\\n"
    + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n" if layout == "ignores-term" else "")
    + "print(1, flush=True)\\ntime.sleep(60)\\n"
)
spawned = subprocess.Popen(
    [sys.executable, "-c", grandchild], stdout=subprocess.PIPE,
    start_new_session=layout == "own-session",
)
spawned.stdout.readline()
print(spawned.pid, flush=True)
time.sleep(60)
"""


class _OwningLaunch(_Launch):
    """A launch whose child started a process of its own (an MCP server, say)."""

    def __init__(self, tmp_path: Path, layout: str) -> None:
        self.state = tmp_path / "host-s1.json"
        host_src = (
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]],"
            " stdout=subprocess.PIPE, text=True)\n"
            "print(child.pid, child.stdout.readline().strip(), flush=True)\n"
            "while True:\n    time.sleep(0.1)\n"
        )
        self.host = subprocess.Popen(
            [sys.executable, "-c", host_src, _OWNER_CHILD, layout],
            start_new_session=True, stdout=subprocess.PIPE, text=True,
            creationflags=no_window_flags(),
        )
        assert self.host.stdout is not None
        child, grandchild = self.host.stdout.readline().split()
        self.child, self.grandchild = int(child), int(grandchild)
        self.authority = {
            "session_id": "s1", "nonce": "this-launch",
            "host_pid": self.host.pid, "child_pid": self.child, "boot_id": _boot(),
            "host_start_ticks": _ticks(self.host.pid), "child_start_ticks": _ticks(self.child),
            "state": "running",
        }
        self.write()

    def stop(self) -> None:
        if sys.platform != "win32":
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(self.grandchild, signal.SIGKILL)
        super().stop()


@linux_only
@pytest.mark.parametrize("layout", ["ignores-term", "own-session"])
def test_owned_descendants_are_signalled_and_confirmed(tmp_path: Path, layout: str) -> None:
    # One ignores SIGTERM inside the Host's process group; the other left the
    # group for a session of its own. Neither may outlive a confirmed reap.
    launch = _OwningLaunch(tmp_path, layout)
    try:
        assert _alive(launch.grandchild)

        result = launch.reap()

        assert (result.returncode, result.stdout.strip()) == (0, "__REAPED__")
        assert not _alive(launch.grandchild)
        assert not _alive(launch.host.pid) and not _alive(launch.child)
    finally:
        launch.stop()


@linux_only
def test_confirmed_cleanup_removes_its_own_authority(launch: _Launch) -> None:
    result = launch.reap(unlink_state=True)

    assert (result.returncode, result.stdout.strip()) == (0, "__REAPED__")
    assert not launch.state.exists()


@linux_only
def test_confirmed_cleanup_keeps_an_authority_a_relaunch_wrote(tmp_path: Path) -> None:
    # The Host exits on SIGTERM after the authority was replaced by another
    # launch's: the reap is confirmed, but the file it would remove is no
    # longer this launch's.
    launch = _Launch(tmp_path, exit_on_term=True)
    try:
        result = launch.reap(unlink_state=True)

        assert (result.returncode, result.stdout.strip()) == (0, "__REAPED__")
        assert json.loads(launch.state.read_text(encoding="utf-8"))["nonce"] == "replacement-launch"
    finally:
        launch.stop()


@linux_only
def test_record_without_authority_is_never_signalled(launch: _Launch) -> None:
    result = launch.reap(state_path="", nonce=None)

    assert result.returncode == 50 and "__REAPED__" not in result.stdout
    assert launch.running()

    launch.stop()
    gone = launch.reap(state_path="", nonce=None)
    assert (gone.returncode, gone.stdout.strip()) == (0, "__REAPED__")


@linux_only
def test_missing_authority_with_a_live_pid_is_not_confirmed(launch: _Launch) -> None:
    launch.state.unlink()

    result = launch.reap()

    assert result.returncode == 48
    assert not reap_confirmed(result.returncode, result.stdout, accept_absent=False)
    assert launch.running()


# ---------------------------------------------------------------------------
# The bridge side: stop and resync send the verified script.
# ---------------------------------------------------------------------------


def _remote_record(**overrides: Any) -> Any:
    from agent_bridge.session_host.host_index import HostRecord

    fields: dict[str, Any] = {
        "session_id": "s1", "port": 4100, "host_pid": 900, "child_pid": 901,
        "boundary": "codespace", "endpoint": {"host_alias": "cs-one"},
        "state_file": "~/.agent-bridge/session-hosts/host-s1.json", "nonce": "this-launch",
    }
    return HostRecord(**{**fields, **overrides})


def _arguments(command: str) -> dict[str, Any]:
    import ast
    import shlex

    words = shlex.split(command)
    assert words[:2] == ["python3", "-c"]
    prefix = words[2].split("\n", 1)[0]
    assert prefix.startswith("ARGS = ")
    parsed: dict[str, Any] = json.loads(ast.literal_eval(prefix[len("ARGS = "):]))
    return parsed


@pytest.fixture
def far_side(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    sent: dict[str, Any] = {"commands": [], "result": SimpleNamespace(exit_code=0, stdout="__REAPED__\n")}

    async def exec_command(_host: str, command: str, **_kwargs: Any) -> Any:
        sent["commands"].append(command)
        return sent["result"]

    monkeypatch.setattr("ssh_manager.ConnectionManager", lambda: SimpleNamespace(
        ensure_connected=AsyncMock(), disconnect=AsyncMock(), exec_command=exec_command,
    ))
    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.ssh_config_from_endpoint",
        lambda endpoint: SimpleNamespace(host_alias="synthetic"),
    )
    return sent


@pytest.mark.asyncio
async def test_remote_reap_sends_the_records_launch_identity(
    session_manager: Any, far_side: dict[str, Any],
) -> None:
    record = _remote_record()

    assert await session_manager._remote_reap(record, record.endpoint)

    assert _arguments(far_side["commands"][0]) == {
        "path": record.state_file, "session_id": "s1", "nonce": "this-launch",
        "pids": [900, 901], "unlink": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [{"nonce": ""}, {"state_file": ""}])
async def test_remote_reap_without_authority_only_confirms_absence(
    session_manager: Any, far_side: dict[str, Any], overrides: dict[str, Any],
) -> None:
    record = _remote_record(**{"state_file": "", "nonce": "", **overrides})

    await session_manager._remote_reap(record, record.endpoint)

    assert _arguments(far_side["commands"][0])["path"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [
    SimpleNamespace(exit_code=46, stdout=""),
    SimpleNamespace(exit_code=49, stdout=""),
    SimpleNamespace(exit_code=0, stdout="__ABSENT__\n"),
])
async def test_unverified_remote_reap_retains_custody(
    session_manager: Any, far_side: dict[str, Any], result: Any,
) -> None:
    far_side["result"] = result
    released = MagicMock()
    session_manager._release_container_lock = released
    record = _remote_record()

    assert not await session_manager._remote_reap(record, record.endpoint)
    released.assert_not_called()


def test_partial_launch_cleanup_keeps_its_prefix_and_unlinks_authority() -> None:
    command = verified_reap_command("/state.json", "s1", expected_nonce="n", unlink_state=True)

    assert command.startswith("python3 -c ")
    assert _arguments(command) == {
        "path": "/state.json", "session_id": "s1", "nonce": "n", "pids": None, "unlink": True,
    }

