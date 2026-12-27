"""Windows probe ownership contracts; no native SSH process is launched."""

from __future__ import annotations

import asyncio
import shutil
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from ssh_manager import config_sources, process, proxy

from agent_ssh import probe


@pytest.mark.parametrize("returncode", [0, 255])
def test_windows_probe_uses_owned_profile_launcher(
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
) -> None:
    config = config_sources.SSHConfig("target", effective_config=(("proxyjump", "jump"),))
    sources: list[tuple[str, dict[str, Any]]] = []

    def source(name: str, **kwargs: Any) -> SimpleNamespace:
        sources.append((name, kwargs))
        return SimpleNamespace(get_ssh_config=lambda: config)

    child = SimpleNamespace(wait=AsyncMock(return_value=returncode))
    spawn = AsyncMock(return_value=child)
    cleanup = AsyncMock()
    monkeypatch.setattr(probe, "IS_WINDOWS", True)
    monkeypatch.setattr(shutil, "which", lambda _name: "selected-ssh")
    monkeypatch.setattr(config_sources, "SSHProfileSource", source)
    monkeypatch.setattr(proxy, "create_ssh_subprocess", spawn)
    monkeypatch.setattr(process, "terminate_ssh_process_tree", cleanup)
    assert probe.probe_alias("target", 8) is (returncode == 0)
    assert sources == [("target", {
        "config_file": None, "resolve_timeout": 8, "ssh_executable": "selected-ssh",
    })]
    assert spawn.await_args is not None
    assert spawn.await_args.args[0] == "selected-ssh"
    assert spawn.await_args.args[-2:] == ("target", "exit 0")
    assert spawn.await_args.kwargs["config"] is config
    cleanup.assert_awaited_once_with(child)


def test_windows_probe_deadline_waits_for_owned_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = config_sources.SSHConfig("target")
    child = SimpleNamespace(wait=AsyncMock(side_effect=asyncio.TimeoutError))
    cleanup = AsyncMock()
    monkeypatch.setattr(probe, "IS_WINDOWS", True)
    monkeypatch.setattr(shutil, "which", lambda _name: "ssh")
    monkeypatch.setattr(
        config_sources, "SSHProfileSource",
        lambda *args, **kwargs: SimpleNamespace(get_ssh_config=lambda: config),
    )
    monkeypatch.setattr(proxy, "create_ssh_subprocess", AsyncMock(return_value=child))
    monkeypatch.setattr(process, "terminate_ssh_process_tree", cleanup)
    assert probe.probe_alias("target", 8) is False
    cleanup.assert_awaited_once_with(child)


def test_windows_probe_cleanup_error_is_not_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = config_sources.SSHConfig("target")
    child = SimpleNamespace(wait=AsyncMock(return_value=0))
    monkeypatch.setattr(probe, "IS_WINDOWS", True)
    monkeypatch.setattr(shutil, "which", lambda _name: "ssh")
    monkeypatch.setattr(
        config_sources, "SSHProfileSource",
        lambda *args, **kwargs: SimpleNamespace(get_ssh_config=lambda: config),
    )
    monkeypatch.setattr(proxy, "create_ssh_subprocess", AsyncMock(return_value=child))
    monkeypatch.setattr(
        process, "terminate_ssh_process_tree",
        AsyncMock(side_effect=RuntimeError("native cleanup unconfirmed")),
    )
    with pytest.raises(RuntimeError, match="cleanup unconfirmed"):
        probe.probe_alias("target", 8)


def test_windows_probe_configuration_error_does_not_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawn = AsyncMock()

    def invalid() -> config_sources.SSHConfig:
        raise ValueError("invalid profile")

    monkeypatch.setattr(probe, "IS_WINDOWS", True)
    monkeypatch.setattr(shutil, "which", lambda _name: "ssh")
    monkeypatch.setattr(
        config_sources, "SSHProfileSource",
        lambda *args, **kwargs: SimpleNamespace(get_ssh_config=invalid),
    )
    monkeypatch.setattr(proxy, "create_ssh_subprocess", spawn)
    with pytest.raises(ValueError, match="invalid profile"):
        probe.probe_alias("target", 8)
    spawn.assert_not_awaited()


def test_windows_probe_refuses_an_unpaired_old_library_before_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawn = AsyncMock()
    monkeypatch.setattr(probe, "IS_WINDOWS", True)
    monkeypatch.delattr(proxy, "WINDOWS_OWNED_PROBE_VERSION")
    monkeypatch.setattr(proxy, "create_ssh_subprocess", spawn)
    with pytest.raises(RuntimeError, match="probe support is unavailable"):
        probe.probe_alias("target", 8)
    spawn.assert_not_awaited()


@pytest.mark.parametrize("support", [None, True, 1.0, 0, 2, "1"])
def test_windows_probe_refuses_invalid_contract_declarations(
    monkeypatch: pytest.MonkeyPatch,
    support: object,
) -> None:
    spawn = AsyncMock()
    monkeypatch.setattr(probe, "IS_WINDOWS", True)
    monkeypatch.setattr(proxy, "WINDOWS_OWNED_PROBE_VERSION", support)
    monkeypatch.setattr(proxy, "create_ssh_subprocess", spawn)
    with pytest.raises(RuntimeError, match="probe support is unavailable"):
        probe.probe_alias("target", 8)
    spawn.assert_not_awaited()


@pytest.mark.parametrize("timeout", [0, -1])
def test_windows_probe_refuses_an_unbounded_deadline_before_launch(
    monkeypatch: pytest.MonkeyPatch,
    timeout: int,
) -> None:
    spawn = AsyncMock()
    monkeypatch.setattr(probe, "IS_WINDOWS", True)
    monkeypatch.setattr(proxy, "create_ssh_subprocess", spawn)
    with pytest.raises(ValueError, match="positive integer"):
        probe.probe_alias("target", timeout)
    spawn.assert_not_awaited()


def test_windows_probe_detail_captures_and_sanitizes_stderr_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = config_sources.SSHConfig("target")
    created: list[object] = []

    async def fake_spawn(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        stderr = asyncio.StreamReader()
        stderr.feed_data(
            b"ssh-proxy: tunnel down token=secret123\r\n"
            b"Connection closed by UNKNOWN port 65535\r\n"
        )
        stderr.feed_eof()
        child = SimpleNamespace(wait=AsyncMock(return_value=255), stderr=stderr)
        created.append(child)
        return child

    cleanup = AsyncMock()
    monkeypatch.setattr(probe, "IS_WINDOWS", True)
    monkeypatch.setattr(shutil, "which", lambda _name: "ssh")
    monkeypatch.setattr(
        config_sources, "SSHProfileSource",
        lambda *args, **kwargs: SimpleNamespace(get_ssh_config=lambda: config),
    )
    monkeypatch.setattr(proxy, "create_ssh_subprocess", fake_spawn)
    monkeypatch.setattr(process, "terminate_ssh_process_tree", cleanup)

    result = probe.probe_alias_detail("target", 8, retries=0)
    assert result.reachable is False
    assert result.attempts == 1
    assert result.returncode == 255
    assert result.reason == "ssh-proxy: tunnel down token=[REDACTED]"
    cleanup.assert_awaited_once_with(created[0])


def test_windows_probe_detail_surfaces_brokered_proxy_stderr_and_stops_on_auth_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = config_sources.SSHConfig("target")
    spawns = 0

    async def fake_spawn(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        nonlocal spawns
        spawns += 1
        stderr = asyncio.StreamReader()
        stderr.feed_data(b"Connection closed by UNKNOWN port 65535\r\n")
        stderr.feed_eof()
        return SimpleNamespace(wait=AsyncMock(return_value=255), stderr=stderr)

    cleanup = AsyncMock()
    monkeypatch.setattr(probe, "IS_WINDOWS", True)
    monkeypatch.setattr(shutil, "which", lambda _name: "ssh")
    monkeypatch.setattr(
        config_sources, "SSHProfileSource",
        lambda *args, **kwargs: SimpleNamespace(get_ssh_config=lambda: config),
    )
    monkeypatch.setattr(proxy, "create_ssh_subprocess", fake_spawn)
    monkeypatch.setattr(
        proxy,
        "take_proxy_stderr",
        lambda _proc: b'ssh-proxy: Permission denied token="quoted-secret"\r\n',
    )
    monkeypatch.setattr(process, "terminate_ssh_process_tree", cleanup)

    result = probe.probe_alias_detail("target", 8, retries=2, retry_delay=0.0)
    assert result.reachable is False
    assert result.attempts == 1
    assert spawns == 1
    assert "Permission denied" in result.reason
    assert "quoted-secret" not in result.reason
    assert "token=[REDACTED]" in result.reason
    assert "Connection closed by UNKNOWN" not in result.reason


def test_windows_probe_detail_retries_transient_timeout_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = config_sources.SSHConfig("target")
    first = SimpleNamespace(wait=AsyncMock(side_effect=asyncio.TimeoutError))
    second = SimpleNamespace(wait=AsyncMock(return_value=0))
    spawn = AsyncMock(side_effect=[first, second])
    cleanup = AsyncMock()
    monkeypatch.setattr(probe, "IS_WINDOWS", True)
    monkeypatch.setattr(shutil, "which", lambda _name: "ssh")
    monkeypatch.setattr(
        config_sources, "SSHProfileSource",
        lambda *args, **kwargs: SimpleNamespace(get_ssh_config=lambda: config),
    )
    monkeypatch.setattr(proxy, "create_ssh_subprocess", spawn)
    monkeypatch.setattr(process, "terminate_ssh_process_tree", cleanup)

    result = probe.probe_alias_detail("target", 8, retries=2, retry_delay=0.0)
    assert result == probe.ProbeResult(reachable=True, attempts=2, returncode=0)
    assert spawn.await_count == 2
    assert cleanup.await_count == 2


def test_windows_probe_detail_drops_truncated_ssh_prefix_before_broker_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = config_sources.SSHConfig("target")

    async def fake_spawn(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        stderr = asyncio.StreamReader()
        # Overflows 8 KiB capture across a multiline quoted secret so `token="`
        # is dropped before the trailing continuation line.
        stderr.feed_data(
            b'token="' + b"Z" * 9000 + b'\nCONTINUATION_SECRET"\n'
            b"Connection closed by UNKNOWN port 65535\n"
        )
        stderr.feed_eof()
        return SimpleNamespace(wait=AsyncMock(return_value=255), stderr=stderr)

    cleanup = AsyncMock()
    monkeypatch.setattr(probe, "IS_WINDOWS", True)
    monkeypatch.setattr(shutil, "which", lambda _name: "ssh")
    monkeypatch.setattr(
        config_sources, "SSHProfileSource",
        lambda *args, **kwargs: SimpleNamespace(get_ssh_config=lambda: config),
    )
    monkeypatch.setattr(proxy, "create_ssh_subprocess", fake_spawn)
    monkeypatch.setattr(
        proxy,
        "take_proxy_stderr",
        lambda _proc: b"Connection closed by UNKNOWN port 65535\n",
    )
    monkeypatch.setattr(process, "terminate_ssh_process_tree", cleanup)

    result = probe.probe_alias_detail("target", 8, retries=0)
    assert result.reachable is False
    assert "ZZZZ" not in result.reason
    assert "CONTINUATION_SECRET" not in result.reason
    assert result.reason == "Connection closed by UNKNOWN port 65535"
