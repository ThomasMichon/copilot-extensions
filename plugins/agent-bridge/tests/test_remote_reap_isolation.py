"""Concurrent far-side stops sharing an endpoint SSH config stay isolated.

Regression coverage for ThomasMichon/copilot-extensions#15679:
overlapping ``_remote_reap_far_side`` calls for two Session Hosts on the same
CodeSpace (or container) must never share a ControlMaster socket or tear each
other's connection down with ``ssh -O exit``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import ssh_manager.manager as manager_mod
import ssh_manager.proxy as proxy_mod
from ssh_manager import SSHConfig
from ssh_manager.platform import MultiplexMode, PlatformInfo

from agent_bridge.session_host import remote_reap
from agent_bridge.session_host.endpoints import endpoint_from_ssh_config
from agent_bridge.session_host.remote_stop import STOP_MARKER

_GONE = (
    STOP_MARKER + json.dumps({"state": "gone", "reason": "host exited", "authority": "kept"})
).encode("utf-8")


@pytest.fixture(autouse=True)
def isolated_codespace_account(monkeypatch: pytest.MonkeyPatch) -> None:
    def verified_environment(
        name: str, *, account: str | None, force_refresh: bool, require_verified_access: bool,
    ) -> tuple[str | None, dict[str, str]]:
        assert name == "shared-box" and require_verified_access
        assert not force_refresh
        return account, {}

    monkeypatch.setattr(
        "agent_bridge.session_host.codespace_transport.resolve_codespace_gh_env",
        verified_environment,
    )


def _codespace_endpoint(*, with_user_mux: bool = False) -> dict[str, Any]:
    extra_options: dict[str, str] = {"StrictHostKeyChecking": "no"}
    if with_user_mux:
        extra_options.update({
            "ControlMaster": "auto",
            "ControlPath": "/tmp/shared-cm-%r@%h:%p",
            "ControlPersist": "yes",
        })
    cfg = SSHConfig(
        host_alias="cs.shared-box.main",
        user="vscode",
        config_file="/tmp/cs-shared.config",
        extra_options=extra_options,
    )
    return endpoint_from_ssh_config(
        cfg, 51000, 0, kind="codespace", extra={"codespace": "shared-box"},
    )


def _container_endpoint() -> dict[str, Any]:
    cfg = SSHConfig(
        host_alias="ctr.shared-box",
        user="dev",
        port=2222,
        identity_file="/tmp/ctr.key",
    )
    return endpoint_from_ssh_config(
        cfg, 52000, 0, kind="container", extra={"container": "shared-box"},
    )


def _record(session_id: str, endpoint: dict[str, Any], *, boundary: str = "codespace") -> SimpleNamespace:
    return SimpleNamespace(
        session_id=session_id,
        boundary=boundary,
        endpoint=endpoint,
        port=4242,
        host_pid=1000 + len(session_id),
        child_pid=2000 + len(session_id),
        nonce=f"nonce-{session_id}",
        state_file=f"/home/vscode/.agent-bridge/session-hosts/host-{session_id}.json",
    )


def _control_options(args: tuple[str, ...]) -> list[str]:
    return [
        value for flag, value in zip(args, args[1:], strict=False)
        if flag == "-o" and value.lower().startswith("control")
    ]


def _control_path(args: tuple[str, ...]) -> str | None:
    for flag, value in zip(args, args[1:], strict=False):
        if flag == "-o" and value.lower().startswith("controlpath="):
            return value.split("=", 1)[1]
    return None


class _SharedSocketRunner:
    """Fake POSIX SSH runner where ``-O exit`` cuts off commands on a shared ControlPath."""

    def __init__(self, *, hold_second: bool = False) -> None:
        self.argv: list[tuple[str, ...]] = []
        self._hold_second = hold_second
        self._exec_count = 0
        self._second_started = asyncio.Event()
        self._release_second = asyncio.Event()
        self._in_flight: dict[str, list[asyncio.Event]] = {}
        self._aborted: dict[str, bool] = {}

    async def spawn(self, *args: str, **_kwargs: Any) -> tuple[Any, None]:
        self.argv.append(args)
        path = _control_path(args)
        if "-O" in args:
            if path and path != "none":
                self._aborted[path] = True
                for waiter in self._in_flight.get(path, ()):
                    waiter.set()
            return _FakeProc(0, b""), None
        if "ControlMaster=yes" in args:
            assert path is not None and path != "none"
            Path(path).touch()
            return _FakeProc(None, b""), None

        self._exec_count += 1
        index = self._exec_count
        runner = self

        class _ExecProc:
            def __init__(self) -> None:
                self.pid = 4000 + index
                self.returncode: int | None = None

            async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:  # noqa: A002
                aborted_event = asyncio.Event()
                if path and path != "none":
                    runner._in_flight.setdefault(path, []).append(aborted_event)
                if runner._hold_second:
                    if index == 1:
                        await runner._second_started.wait()
                    elif index == 2:
                        runner._second_started.set()
                        if path and path != "none":
                            await aborted_event.wait()
                        else:
                            await runner._release_second.wait()
                if path and path != "none" and runner._aborted.get(path):
                    self.returncode = 255
                    return b"", b"mux closed"
                self.returncode = 0
                return _GONE, b""

            async def wait(self) -> int:
                return self.returncode or 0

        return _ExecProc(), None

    def release_second(self) -> None:
        self._release_second.set()


class _FakeProc:
    def __init__(self, returncode: int | None, stdout: bytes) -> None:
        self.pid = 4999
        self.returncode = returncode
        self._stdout = stdout
        self.stderr: asyncio.StreamReader | None = None

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:  # noqa: A002
        return self._stdout, b""

    async def wait(self) -> int:
        return self.returncode or 0


def _install_posix_ssh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner: _SharedSocketRunner,
) -> None:
    platform = PlatformInfo(
        mode=MultiplexMode.CONTROL_MASTER,
        socket_dir=tmp_path / "sockets",
        max_socket_path=108,
    )
    monkeypatch.setattr(manager_mod, "detect_platform", lambda: platform)
    monkeypatch.setattr(proxy_mod, "spawn_in_kill_on_close_job", runner.spawn)
    monkeypatch.setattr(proxy_mod, "_is_windows", lambda: False)


@pytest.mark.asyncio
async def test_concurrent_stops_on_same_endpoint_never_multiplex_or_share_control_path(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    runner = _SharedSocketRunner()
    _install_posix_ssh(monkeypatch, tmp_path, runner)
    endpoint = _codespace_endpoint(with_user_mux=True)
    rec_a = _record("sess-a", endpoint)
    rec_b = _record("sess-b", endpoint)

    res_a, res_b = await asyncio.gather(
        session_manager._remote_reap_far_side(rec_a, endpoint),
        session_manager._remote_reap_far_side(rec_b, endpoint),
    )

    assert (res_a, res_b) == (True, True)
    assert len(runner.argv) == 2
    for args in runner.argv:
        assert _control_options(args) == [
            "ControlMaster=no", "ControlPath=none", "ControlPersist=no",
        ]
        assert "ControlMaster=yes" not in args
        assert "-O" not in args
        assert "vscode@cs.shared-box.main" in args
        assert args[-2] == "vscode@cs.shared-box.main"


@pytest.mark.asyncio
async def test_overlapping_stops_both_confirm_gone_without_breaking_each_other(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    runner = _SharedSocketRunner(hold_second=True)
    _install_posix_ssh(monkeypatch, tmp_path, runner)
    endpoint = _codespace_endpoint()
    rec_a = _record("sess-a", endpoint)
    rec_b = _record("sess-b", endpoint)

    task_a = asyncio.create_task(session_manager._remote_reap_far_side(rec_a, endpoint))
    task_b = asyncio.create_task(session_manager._remote_reap_far_side(rec_b, endpoint))
    assert await task_a is True
    runner.release_second()
    assert await task_b is True
    assert not any("-O" in args for args in runner.argv)
    assert not any("ControlMaster=yes" in args for args in runner.argv)


@pytest.mark.asyncio
async def test_container_endpoint_stop_confirms_gone_without_multiplexing(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    runner = _SharedSocketRunner()
    _install_posix_ssh(monkeypatch, tmp_path, runner)
    endpoint = _container_endpoint()
    rec = _record("sess-ctr", endpoint, boundary="container")

    assert await session_manager._remote_reap_far_side(rec, endpoint) is True
    assert len(runner.argv) == 1
    assert _control_options(runner.argv[0]) == [
        "ControlMaster=no", "ControlPath=none", "ControlPersist=no",
    ]
    assert "-p" in runner.argv[0] and "2222" in runner.argv[0]
    assert "-i" in runner.argv[0] and "/tmp/ctr.key" in runner.argv[0]


@pytest.mark.asyncio
async def test_stop_timeout_terminates_ssh_tree_and_returns_unconfirmed(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    terminated: list[Any] = []

    class _HangingProc:
        returncode: int | None = None

        async def communicate(self) -> tuple[bytes, bytes]:
            await asyncio.Event().wait()
            return b"", b""

    proc = _HangingProc()

    async def spawn(*_args: str, **_kwargs: Any) -> Any:
        return proc

    async def terminate(target: Any) -> None:
        terminated.append(target)

    monkeypatch.setattr(remote_reap, "_STOP_TIMEOUT", 0.02)
    monkeypatch.setattr(remote_reap, "create_ssh_subprocess", spawn)
    monkeypatch.setattr(remote_reap, "terminate_ssh_process_tree", terminate)
    endpoint = _codespace_endpoint()
    rec = _record("sess-timeout", endpoint)

    assert await session_manager._remote_reap_far_side(rec, endpoint) is False
    assert terminated == [proc]


@pytest.mark.asyncio
async def test_stop_cancellation_terminates_ssh_tree_and_propagates(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    terminated: list[Any] = []

    class _HangingProc:
        returncode: int | None = None

        async def communicate(self) -> tuple[bytes, bytes]:
            started.set()
            await asyncio.Event().wait()
            return b"", b""

    proc = _HangingProc()

    async def spawn(*_args: str, **_kwargs: Any) -> Any:
        return proc

    async def terminate(target: Any) -> None:
        terminated.append(target)

    monkeypatch.setattr(remote_reap, "create_ssh_subprocess", spawn)
    monkeypatch.setattr(remote_reap, "terminate_ssh_process_tree", terminate)
    endpoint = _codespace_endpoint()
    rec = _record("sess-cancel", endpoint)

    task = asyncio.create_task(session_manager._remote_reap_far_side(rec, endpoint))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert terminated == [proc]
