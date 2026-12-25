"""Integration tests for the one-off ``agent-codespaces ssh`` Connection Owner
defer (dotfiles#1345, slice 2c).

Drives the SSH handler and CLI parser with external SSH / provisioning seams
mocked so the hold/skip/release and admission wiring is exercised:

- when the Owner is live + enabled, ``_cmd_ssh`` does NOT stand up its own relay
  and places a hold that is released on cleanup; and
- a busy target (``TargetBusyError`` before the run) does NOT leak a hold --
  the hold is placed only *after* the target lock is acquired; and
- failed relay admission stops downstream work while preserving cleanup.

The connect loop returns a fake connection and the cross-harness fence is forced
False so ``_run`` returns right after the relay decision, exercising the cleanup
``finally`` (hold release) without mocking the entire provisioning pipeline.
"""

from __future__ import annotations

import argparse
import asyncio
import types
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import ssh_manager
from agent_codespaces import __main__ as m
from agent_codespaces import connection_owner as owner


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(owner, "OWNER_FILE", tmp_path / "connection-owner.json")
    monkeypatch.setattr(owner, "_LOCK_FILE", tmp_path / "connection-owner.lock")
    monkeypatch.setattr(owner, "LIVE_FILE", tmp_path / "connection-owner.live.json")
    monkeypatch.setattr(owner, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(owner, "ensure_runtime_dir", lambda: None)
    return tmp_path


class _FakeConn:
    config = types.SimpleNamespace()


class _FakeManager:
    def __init__(self) -> None:
        self.disconnected: list[str] = []
        self.commands: list[tuple[str, str, dict[str, Any]]] = []

    async def ensure_connected(
        self, name: str, source: Any, port_forwards: Any,
    ) -> _FakeConn:
        return _FakeConn()

    async def disconnect(self, name: str) -> None:
        self.disconnected.append(name)

    async def exec_command(
        self, name: str, command: str, **kwargs: Any,
    ) -> types.SimpleNamespace:
        self.commands.append((name, command, kwargs))
        return types.SimpleNamespace(
            exit_code=0, stdout="OK\n", stderr="", timed_out=False,
        )


class _FakeLock:
    busy = False  # per-test toggle

    def __init__(self, target: str, op: str | None = None) -> None:
        self.target = target
        self.released = False

    def acquire(self, force: bool = False) -> None:
        if _FakeLock.busy:
            raise ssh_manager.TargetBusyError(
                self.target,
                cast(Any, types.SimpleNamespace(pid=1, op="stdio", age_seconds=1.0)),
            )

    def release(self) -> None:
        self.released = True


def _args(name: str = "cs-test") -> argparse.Namespace:
    return argparse.Namespace(
        name=name,
        no_relay=False,
        remote_cmd="true",
        stdio=False,
        force=False,
        force_claim=False,
        no_provision=False,
        timeout=60.0,
    )


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch, store: Path) -> types.SimpleNamespace:
    monkeypatch.setenv("AGENT_CODESPACES_DISABLE_CLAIM", "1")
    monkeypatch.setattr(m, "CodespaceSource", lambda *a, **k: object())

    import agent_codespaces.lifecycle as lifecycle
    monkeypatch.setattr(lifecycle, "account_for_codespace", lambda name: None)
    monkeypatch.setattr(
        "agent_codespaces.gh_account.credential_account_for_codespace",
        lambda name: None,
    )

    monkeypatch.setattr(
        m,
        "load_merged_config",
        lambda *a, **k: types.SimpleNamespace(
            credentials=types.SimpleNamespace(
                ado_host=None, feed_token_env=None, relay_port=3000
            ),
            connection_owner=types.SimpleNamespace(
                enabled=True, reconcile_interval=15.0
            ),
        ),
    )

    import agent_codespaces.relay_launch as relay_launch
    monkeypatch.setattr(relay_launch, "effective_relay_port", lambda config: 3000)
    monkeypatch.setattr(m, "_clear_status_quietly", lambda name: None)

    import agent_codespaces.coordination as coordination
    monkeypatch.setattr(coordination, "owner_ref", lambda **k: None)

    monkeypatch.setattr(m, "_relay_listening", lambda port, timeout=0.5: True)

    import agent_codespaces.relay_token as relay_token
    monkeypatch.setattr(relay_token, "token_for", lambda name, **kw: "tok")

    manager = _FakeManager()
    lock = _FakeLock("cs-test")
    monkeypatch.setattr(ssh_manager, "ConnectionManager", lambda: manager)
    monkeypatch.setattr(ssh_manager, "TargetLock", lambda *a, **k: lock)

    # Force the live-defer decision without a real daemon; keep hold/release real.
    monkeypatch.setattr(
        owner, "should_defer_to_owner", lambda *a, **k: not k.get("no_relay", False)
    )

    async def _served(name: str, **k: Any) -> bool:
        return True

    monkeypatch.setattr(owner, "await_owner_relay", _served)

    calls = {"relay": 0}

    async def _relay_spy(*a: Any, **k: Any) -> None:
        calls["relay"] += 1
        return None

    monkeypatch.setattr(m, "_start_supervised_relay", _relay_spy)

    async def _fence(*a: Any, **k: Any) -> bool:
        return False  # early clean return after the relay decision

    monkeypatch.setattr(m, "_check_cross_harness_fence", _fence)

    _FakeLock.busy = False
    return types.SimpleNamespace(calls=calls, manager=manager, lock=lock)


def test_ssh_defers_and_releases_hold(
    monkeypatch: pytest.MonkeyPatch, harness: types.SimpleNamespace,
) -> None:
    released = {"n": 0}
    real_release = owner.release

    def _rel(name: str, tenant: str | None = None, **k: Any) -> owner.OwnerHold | None:
        released["n"] += 1
        return real_release(name, tenant, **k)

    monkeypatch.setattr(owner, "release", _rel)

    m._cmd_ssh(_args())

    # Deferred to the Owner -> never stood up its own relay.
    assert harness.calls["relay"] == 0
    # Hold was placed then released on cleanup -> registry empty, release called.
    assert released["n"] >= 1
    assert owner.list_holds() == []


def test_ssh_busy_target_does_not_leak_hold(harness: types.SimpleNamespace) -> None:
    _FakeLock.busy = True
    rc = m._cmd_ssh(_args())
    assert rc == m._BUSY_EXIT
    # The hold is placed only AFTER the lock is acquired, so a busy reject leaks
    # nothing and never stands up a relay.
    assert owner.list_holds() == []
    assert harness.calls["relay"] == 0


@pytest.mark.parametrize("defer_to_owner", [True, False], ids=["owner", "direct"])
@pytest.mark.parametrize("entrypoint", ["command", "cli"])
def test_ssh_refuses_failed_relay_before_downstream_work(
    monkeypatch: pytest.MonkeyPatch,
    harness: types.SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    defer_to_owner: bool,
    entrypoint: str,
) -> None:
    monkeypatch.setattr(owner, "should_defer_to_owner", lambda *a, **k: defer_to_owner)

    async def unavailable(*a: Any, **k: Any) -> bool:
        return False

    async def downstream(*a: Any, **k: Any) -> bool:
        pytest.fail("failed relay admission reached downstream work")

    monkeypatch.setattr(owner, "await_owner_relay", unavailable)
    monkeypatch.setattr(m, "_check_cross_harness_fence", downstream)

    if entrypoint == "cli":
        rc = m.main(["ssh", "cs-test", "--remote-cmd", "true"])
    else:
        rc = m._cmd_ssh(_args())

    assert rc == 1
    assert "credential relay" in capsys.readouterr().err.lower()
    assert harness.manager.disconnected == ["cs-test"]
    assert harness.lock.released
    assert owner.list_holds() == []
    assert harness.calls["relay"] == (0 if defer_to_owner else 1)
    assert harness.manager.commands == []


@pytest.mark.parametrize("mode", ["owner", "direct", "no-relay"])
def test_ssh_preserves_successful_relay_and_explicit_no_relay(
    monkeypatch: pytest.MonkeyPatch, harness: types.SimpleNamespace, mode: str,
) -> None:
    calls: list[str] = []

    class Relay:
        async def stop(self) -> None:
            calls.append("stop")

    async def ready(*a: Any, **k: Any) -> Relay:
        calls.append("start")
        return Relay()

    monkeypatch.setattr(
        owner, "should_defer_to_owner", lambda *a, **k: mode == "owner"
    )
    monkeypatch.setattr(m, "_start_supervised_relay", ready)
    args = _args()
    args.no_relay = mode == "no-relay"

    assert m._cmd_ssh(args) == m._BUSY_EXIT
    assert calls == (["start", "stop"] if mode == "direct" else [])
    assert harness.lock.released
    assert owner.list_holds() == []
    assert len(harness.manager.commands) == (0 if mode == "no-relay" else 1)


@pytest.mark.parametrize("defer_to_owner", [True, False], ids=["owner", "direct"])
@pytest.mark.parametrize("failure", ["missing", "wrong-service", "transport"])
def test_ssh_refuses_unserved_relay_before_downstream_work(
    monkeypatch: pytest.MonkeyPatch,
    harness: types.SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    defer_to_owner: bool,
    failure: str,
) -> None:
    import agent_codespaces.relay_launch as relay_launch

    probes: list[tuple[str, str, dict[str, Any]]] = []
    relay = types.SimpleNamespace(stop=AsyncMock())
    monkeypatch.setattr(owner, "should_defer_to_owner", lambda *a, **k: defer_to_owner)
    monkeypatch.setattr(m, "_start_supervised_relay", AsyncMock(return_value=relay))
    monkeypatch.setattr(relay_launch, "DEFAULT_RELAY_SERVING_TIMEOUT", 0.3)
    monkeypatch.setattr(relay_launch, "_RELAY_SERVING_POLL_INTERVAL", 0.01)

    async def run(name: str, command: str, **kwargs: Any) -> types.SimpleNamespace:
        probes.append((name, command, kwargs))
        if failure == "transport":
            raise ConnectionError("probe transport unavailable")
        return types.SimpleNamespace(
            exit_code=1 if failure == "missing" else 0,
            stdout="" if failure == "missing" else "NOT OK\n",
            stderr="", timed_out=False,
        )

    async def downstream(*a: Any, **k: Any) -> bool:
        pytest.fail("unserved relay reached downstream work")

    monkeypatch.setattr(harness.manager, "exec_command", run)
    monkeypatch.setattr(m, "_check_cross_harness_fence", downstream)

    assert m.main(["ssh", "cs-test", "--remote-cmd", "true", "--timeout", "90"]) == 1
    assert "credential relay" in capsys.readouterr().err.lower()
    if failure == "missing":
        assert len(probes) >= 2
    else:
        assert len(probes) == 1
    assert probes[0][0] == "cs-test"
    assert "/dev/tcp/127.0.0.1/3000" in probes[0][1]
    assert 0 < probes[0][2]["timeout"] <= 0.3
    assert harness.manager.disconnected == ["cs-test"]
    assert harness.lock.released
    assert owner.list_holds() == []
    assert relay.stop.await_count == (0 if defer_to_owner else 1)


@pytest.mark.parametrize("defer_to_owner", [True, False], ids=["owner", "direct"])
def test_ssh_retries_transient_relay_probe_until_serving(
    monkeypatch: pytest.MonkeyPatch, harness: types.SimpleNamespace, defer_to_owner: bool,
) -> None:
    import agent_codespaces.relay_launch as relay_launch

    attempts = 0
    relay = types.SimpleNamespace(stop=AsyncMock())
    monkeypatch.setattr(owner, "should_defer_to_owner", lambda *a, **k: defer_to_owner)
    monkeypatch.setattr(m, "_start_supervised_relay", AsyncMock(return_value=relay))
    monkeypatch.setattr(relay_launch, "DEFAULT_RELAY_SERVING_TIMEOUT", 2.0)
    monkeypatch.setattr(relay_launch, "_RELAY_SERVING_POLL_INTERVAL", 0.01)

    async def run(name: str, command: str, **kwargs: Any) -> types.SimpleNamespace:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return types.SimpleNamespace(exit_code=1, stdout="", stderr="", timed_out=False)
        return types.SimpleNamespace(exit_code=0, stdout="OK\n", stderr="", timed_out=False)

    monkeypatch.setattr(harness.manager, "exec_command", run)

    assert m._cmd_ssh(_args()) == m._BUSY_EXIT
    assert attempts == 3
    assert relay.stop.await_count == (0 if defer_to_owner else 1)


def test_ssh_defers_and_adopts_owner_active_relay_port(
    monkeypatch: pytest.MonkeyPatch, harness: types.SimpleNamespace,
) -> None:
    """When Connection Owner already serves a CodeSpace on an earlier listen
    port after agent-bridge restarted on a new ephemeral port, ssh adopts the
    Owner's active listen port for both the readiness probe and remote env."""
    probes: list[str] = []
    monkeypatch.setattr(owner, "owner_relay_port", lambda name: 51111 if name == "cs-test" else None)

    async def run(name: str, command: str, **kwargs: Any) -> types.SimpleNamespace:
        probes.append(command)
        return types.SimpleNamespace(exit_code=0, stdout="OK\n", stderr="", timed_out=False)

    monkeypatch.setattr(harness.manager, "exec_command", run)

    assert m._cmd_ssh(_args()) == m._BUSY_EXIT
    assert len(probes) == 1
    assert "/dev/tcp/127.0.0.1/51111" in probes[0]


@pytest.mark.parametrize("defer_to_owner", [True, False], ids=["owner", "direct"])
def test_ssh_retries_after_per_probe_timeout_until_serving(
    monkeypatch: pytest.MonkeyPatch, harness: types.SimpleNamespace, defer_to_owner: bool,
) -> None:
    import agent_codespaces.relay_launch as relay_launch

    attempts = 0
    relay = types.SimpleNamespace(stop=AsyncMock())
    monkeypatch.setattr(owner, "should_defer_to_owner", lambda *a, **k: defer_to_owner)
    monkeypatch.setattr(m, "_start_supervised_relay", AsyncMock(return_value=relay))
    monkeypatch.setattr(relay_launch, "DEFAULT_RELAY_SERVING_TIMEOUT", 2.0)
    monkeypatch.setattr(relay_launch, "_RELAY_SERVING_POLL_INTERVAL", 0.01)

    async def run(name: str, command: str, **kwargs: Any) -> types.SimpleNamespace:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise asyncio.TimeoutError("probe timed out")
        return types.SimpleNamespace(exit_code=0, stdout="OK\n", stderr="", timed_out=False)

    monkeypatch.setattr(harness.manager, "exec_command", run)

    assert m._cmd_ssh(_args()) == m._BUSY_EXIT
    assert attempts == 2
    assert relay.stop.await_count == (0 if defer_to_owner else 1)


def test_ssh_provisioning_helpers_use_adopted_owner_relay_port(
    monkeypatch: pytest.MonkeyPatch, harness: types.SimpleNamespace,
) -> None:
    """Adopted Owner remote listen port flows into dotfiles and harness provisioning."""
    monkeypatch.setattr(
        m,
        "load_merged_config",
        lambda *a, **k: types.SimpleNamespace(
            credentials=types.SimpleNamespace(
                ado_host=None, feed_token_env=None, relay_port=3000,
            ),
            connection_owner=types.SimpleNamespace(
                enabled=True, reconcile_interval=15.0,
            ),
            dotfiles_repo="example/dotfiles",
            harness_repo="example/harness",
        ),
    )
    monkeypatch.setattr(owner, "owner_relay_port", lambda name: 51111 if name == "cs-test" else None)

    async def allow_fence(*a: Any, **k: Any) -> bool:
        return True

    async def noop_async(*a: Any, **k: Any) -> None:
        return None

    async def no_plugins(*a: Any, **k: Any) -> list[str]:
        return []

    executed: list[str] = []

    async def run(name: str, command: str, **kwargs: Any) -> types.SimpleNamespace:
        executed.append(command)
        if "/dev/tcp/127.0.0.1/" in command:
            return types.SimpleNamespace(exit_code=0, stdout="OK\n", stderr="", timed_out=False)
        return types.SimpleNamespace(exit_code=0, stdout="", stderr="", timed_out=False)

    monkeypatch.setattr(harness.manager, "exec_command", run)
    monkeypatch.setattr(m, "_check_cross_harness_fence", allow_fence)
    monkeypatch.setattr(m, "_provision_relay_helpers", noop_async)
    monkeypatch.setattr(m, "_provision_repo_hooks", noop_async)
    monkeypatch.setattr(m, "_register_codespace_plugins", no_plugins)
    monkeypatch.setattr(m, "_verify_remote_auth", noop_async)
    monkeypatch.setattr(m, "_should_warm_auth_cache", lambda *a, **k: False)
    monkeypatch.setattr(m, "_interactive_ssh", lambda *a, **k: 0)

    args = _args()
    args.remote_cmd = None  # exercise full (non-diagnostic) provisioning path
    assert m._cmd_ssh(args) == 0

    dotfiles_cmds = [cmd for cmd in executed if "example/dotfiles" in cmd]
    harness_cmds = [cmd for cmd in executed if "example/harness" in cmd]
    assert len(dotfiles_cmds) == 1
    assert len(harness_cmds) == 1
    assert "51111" in dotfiles_cmds[0] and "LC_GIT_CREDENTIAL_RELAY=3000" not in dotfiles_cmds[0]
    assert "51111" in harness_cmds[0] and "LC_GIT_CREDENTIAL_RELAY=3000" not in harness_cmds[0]


@pytest.mark.parametrize("defer_to_owner", [True, False], ids=["owner", "direct"])
def test_ssh_cancelled_protocol_probe_preserves_cleanup(
    monkeypatch: pytest.MonkeyPatch, harness: types.SimpleNamespace, defer_to_owner: bool,
) -> None:
    relay = types.SimpleNamespace(stop=AsyncMock())
    monkeypatch.setattr(owner, "should_defer_to_owner", lambda *a, **k: defer_to_owner)
    monkeypatch.setattr(m, "_start_supervised_relay", AsyncMock(return_value=relay))
    monkeypatch.setattr(
        harness.manager, "exec_command", AsyncMock(side_effect=asyncio.CancelledError),
    )

    async def downstream(*a: Any, **k: Any) -> bool:
        pytest.fail("cancelled protocol probe reached downstream work")

    monkeypatch.setattr(m, "_check_cross_harness_fence", downstream)

    with pytest.raises(asyncio.CancelledError):
        m._cmd_ssh(_args())
    assert harness.manager.disconnected == ["cs-test"]
    assert harness.lock.released
    assert owner.list_holds() == []
    assert relay.stop.await_count == (0 if defer_to_owner else 1)


def test_ssh_overall_timeout_bounds_and_cancels_hanging_bridge_ensure(
    monkeypatch: pytest.MonkeyPatch,
    harness: types.SimpleNamespace,
    tmp_path: Path,
) -> None:
    import sys
    import time
    from agent_codespaces import relay_ensure

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    monkeypatch.delenv("AGENT_CODESPACES_NO_BRIDGE_ENSURE", raising=False)
    monkeypatch.setattr(m, "_relay_listening", lambda port, timeout=0.5: False)
    # Use a real sleeping subprocess to prove cancellation kills it within the overall timeout.
    monkeypatch.setattr(
        relay_ensure,
        "_bridge_cli_command",
        lambda: ([sys.executable, "-c", "import time; time.sleep(30)"], {}),
    )

    started = time.monotonic()
    rc = m.main(["ssh", "cs-test", "--remote-cmd", "true", "--timeout", "0.25"])
    elapsed = time.monotonic() - started

    assert rc == 124
    assert elapsed < 5.0
    assert harness.lock.released
    assert owner.list_holds() == []
