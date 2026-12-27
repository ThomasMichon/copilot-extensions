"""A retiring far-side launch keeps its venue reserved across a daemon restart.

The restarted daemon holds no TargetLock and its predecessor's lock names a
dead PID, so another session or a local CLI could take the container or
CodeSpace while the retiring Host may still be running. Startup, the
heartbeat's interrupted-retirement pass and remote recovery re-acquire the
lock without adopting the launch; only the confirmed stop releases it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge.session_host.host_index import HostIndex, HostRecord, is_retiring
from agent_bridge.spawn_target import SpawnTarget
from test_remote_retirement import (  # noqa: F401 -- far_side is a fixture
    _make_due, _record, _retiring, _session, _settle, far_side,
)

_CLI = """
import os, sys
from pathlib import Path
from ssh_manager.locks import TargetBusyError, TargetLock
lock = TargetLock(sys.argv[1], op=sys.argv[2], directory=Path(sys.argv[3]))
try:
    lock.acquire()
except TargetBusyError:
    print("busy", flush=True)
    sys.exit(0)
print("held", flush=True)
if sys.argv[4] == "crash":
    os._exit(0)
if sys.argv[4] == "hold":
    sys.stdin.read()
lock.release()
"""


def _cli(locks: Path, key: str, *, op: str = "copilot", mode: str = "release") -> str:
    """Another process (a predecessor daemon or a local CLI) takes ``key``."""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    return subprocess.run(
        [sys.executable, "-c", _CLI, key, op, str(locks), mode],
        capture_output=True, text=True, check=True, env=env, timeout=60,
    ).stdout.strip()


@pytest.fixture
def locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "locks"
    monkeypatch.setattr("ssh_manager.locks.locks_dir", lambda: path)
    return path


@pytest.fixture
def restarted(session_manager: Any, locks: Path) -> Any:
    """A fresh daemon: the real target release runs on a confirmed stop."""
    session_manager._kill_forward_sync = MagicMock()
    return session_manager


def _container() -> HostRecord:
    return _retiring(_record(
        boundary="container",
        endpoint={"kind": "container", "container": "box", "host_alias": "x"},
    ))


def _codespace() -> HostRecord:
    return _retiring(_record(endpoint={"kind": "codespace", "codespace": "cs-one"}))


_VENUES = [
    pytest.param(_container, "container:box", "container", id="container"),
    pytest.param(_codespace, "cs-one", "codespace", id="codespace"),
]


def _competing_session(manager: Any, kind: str, *, owner: str = "s2") -> None:
    if kind == "container":
        manager._acquire_container_lock(owner, "box")
    else:
        manager._acquire_codespace_lock(owner, "cs-one")


@pytest.mark.asyncio
@pytest.mark.parametrize(("make", "key", "kind"), _VENUES)
async def test_a_restart_reserves_the_retiring_venue_until_its_stop_is_confirmed(
    restarted: Any, locks: Path, far_side: dict[str, Any],  # noqa: F811
    make: Any, key: str, kind: str,
) -> None:
    assert _cli(locks, key, op="session-host", mode="crash") == "held"  # the old daemon
    restarted._host_index.register(make())
    far_side["state"] = "pending"

    assert await restarted._finish_interrupted_retirements() == 0

    with pytest.raises(RuntimeError, match="already owned by bridge session s1"):
        _competing_session(restarted, kind)
    assert _cli(locks, key) == "busy"
    assert await restarted.retry_remote_retirements() == 1
    await _settle(restarted)
    assert is_retiring(restarted._host_index.get("s1"))
    assert _cli(locks, key) == "busy"  # an unconfirmed stop keeps it

    far_side["state"] = "gone"
    _make_due(restarted)
    assert await restarted.retry_remote_retirements() == 1
    await _settle(restarted)

    assert restarted._host_index.get("s1") is None
    assert _cli(locks, key) == "held"
    _competing_session(restarted, kind)


@pytest.mark.asyncio
@pytest.mark.parametrize(("make", "key", "kind"), _VENUES)
async def test_reattach_reserves_before_its_first_await(
    restarted: Any, locks: Path, far_side: dict[str, Any],  # noqa: F811
    make: Any, key: str, kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restarted._host_index.register(make())
    seen: list[str] = []

    async def first_await(*_args: Any, **_kwargs: Any) -> int:
        seen.append(_cli(locks, key))
        return 0

    monkeypatch.setattr(restarted, "_recover_remote_host_records", first_await)
    await restarted.reattach_session_hosts(recover_cold=False)

    assert seen and set(seen) == {"busy"}
    assert _cli(locks, key) == "busy"


@pytest.mark.asyncio
async def test_remote_recovery_reserves_a_skipped_retiring_launch(
    restarted: Any, locks: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def build(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a retiring launch is never rebuilt")

    monkeypatch.setattr(
        "agent_bridge.session_host.codespace_transport.build_codespace_spawner", build,
    )
    _session(restarted, SpawnTarget(type="codespace", cwd="/w", codespace={"name": "cs-one"}))
    restarted._host_index.register(_retiring(_record(extra={"remote_authority_v2": True})))

    assert await restarted._recover_remote_host_records(session_ids={"s1"}) == 0

    assert restarted._codespace_lock_sessions == {"s1": "cs-one"}
    assert _cli(locks, "cs-one") == "busy"


def _venue_session(manager: Any, kind: str) -> None:
    if kind == "container":
        target = SpawnTarget(type="command", cwd="/w", container={"name": "box"})
    else:
        target = SpawnTarget(type="codespace", cwd="/w", codespace={"name": "cs-one"})
    _session(manager, target)


def _recovering(monkeypatch: pytest.MonkeyPatch, kind: str, answer: Any) -> None:
    """A far-side recovery whose inspection runs ``answer`` (another writer races it)."""

    class Spawner:
        boundary = kind

        async def can_inspect_without_wake(self) -> bool:
            return True

        async def recover_record(self, _session_id: str) -> Any:
            return answer()

    for module in ("container", "codespace"):
        monkeypatch.setattr(
            f"agent_bridge.session_host.{module}_transport.build_{module}_spawner",
            lambda *_args, **_kwargs: Spawner(),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("pre_held", [True, False], ids=["pre-held", "unheld"])
@pytest.mark.parametrize(("make", "key", "kind"), _VENUES)
async def test_recovery_finding_no_authority_keeps_another_writers_retirement(
    restarted: Any, locks: Path, far_side: dict[str, Any],  # noqa: F811
    make: Any, key: str, kind: str, pre_held: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _venue_session(restarted, kind)
    live = replace(make(), extra={"remote_authority_v2": True})
    restarted._host_index.register(live)
    if pre_held:
        _competing_session(restarted, kind, owner="s1")
    path = restarted._host_index._path

    def answer() -> None:
        # Another bridge commits a reap decision while this recovery reads the
        # far side, whose missing authority file proves no exit.
        HostIndex(path).fenced_launch("s1", live, replacement=_retiring(live))
        return None

    _recovering(monkeypatch, kind, answer)
    assert await restarted._recover_remote_host_records(session_ids={"s1"}) == 0

    kept = HostIndex(path).get("s1")
    assert kept is not None and is_retiring(kept)
    assert kept.created_at == live.created_at
    assert _cli(locks, key) == "busy"
    with pytest.raises(RuntimeError, match="already owned by bridge session s1"):
        _competing_session(restarted, kind)

    # The retirement's verified stop retires the record and frees the venue.
    await restarted._finish_interrupted_retirements()
    assert await restarted.retry_remote_retirements() == 1
    await _settle(restarted)
    assert HostIndex(path).get("s1") is None
    assert _cli(locks, key) == "held"


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["retiring", "replaced"])
@pytest.mark.parametrize(("make", "key", "kind"), _VENUES)
async def test_live_recovery_keeps_a_reclaimed_venue_only_for_a_retirement(
    restarted: Any, locks: Path, far_side: dict[str, Any],  # noqa: F811
    make: Any, key: str, kind: str, race: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _venue_session(restarted, kind)
    live = replace(make(), extra={"remote_authority_v2": True})
    restarted._host_index.register(live)
    path = restarted._host_index._path
    other = replace(live, nonce="another-launch", host_pid=950, child_pid=951)

    def answer() -> Any:
        # Another bridge commits while this recovery reads the far side, which
        # still answers live for the inspected launch.
        replacement = _retiring(live) if race == "retiring" else other
        HostIndex(path).fenced_launch("s1", live, replacement=replacement)
        return replace(live)

    _recovering(monkeypatch, kind, answer)
    assert await restarted._recover_remote_host_records(session_ids={"s1"}) == 0

    kept = HostIndex(path).get("s1")
    assert kept is not None
    if race == "replaced":
        # A different, live launch owns the venue; the reclaimed lock is dropped.
        assert kept.nonce == "another-launch" and not is_retiring(kept)
        assert _cli(locks, key) == "held"
        return
    assert is_retiring(kept) and kept.created_at == live.created_at
    assert _cli(locks, key) == "busy"
    with pytest.raises(RuntimeError, match="already owned by bridge session s1"):
        _competing_session(restarted, kind)

    await restarted._finish_interrupted_retirements()
    assert await restarted.retry_remote_retirements() == 1
    await _settle(restarted)
    assert HostIndex(path).get("s1") is None
    assert _cli(locks, key) == "held"


def _orphan(make: Any) -> HostRecord:
    rec: HostRecord = make()
    return replace(rec, extra={k: v for k, v in rec.extra.items() if k != "retiring"})


@pytest.mark.asyncio
@pytest.mark.parametrize(("make", "key", "kind"), _VENUES)
async def test_startup_reaping_an_unmarked_orphan_reserves_its_venue(
    restarted: Any, locks: Path, far_side: dict[str, Any],  # noqa: F811
    make: Any, key: str, kind: str,
) -> None:
    restarted._host_index.register(_orphan(make))
    far_side["state"] = "pending"

    await restarted.reattach_session_hosts(recover_cold=False)
    await _settle(restarted)

    assert is_retiring(restarted._host_index.get("s1"))
    assert len(far_side["commands"]) == 1  # its stop ran, unconfirmed
    assert _cli(locks, key) == "busy"
    with pytest.raises(RuntimeError, match="already owned by bridge session s1"):
        _competing_session(restarted, kind)

    far_side["state"] = "gone"
    _make_due(restarted)
    assert await restarted.retry_remote_retirements() == 1
    await _settle(restarted)
    assert restarted._host_index.get("s1") is None
    assert _cli(locks, key) == "held"


@pytest.mark.parametrize(("make", "key", "kind"), _VENUES)
def test_a_reap_refused_by_a_different_live_launch_drops_its_new_reservation(
    restarted: Any, locks: Path, far_side: dict[str, Any],  # noqa: F811
    make: Any, key: str, kind: str,
) -> None:
    from agent_bridge.session_host_launch_fence import LaunchFencePendingError

    orphan = _orphan(make)
    restarted._host_index.register(orphan)
    other = replace(orphan, nonce="another-launch", host_pid=950, child_pid=951)
    HostIndex(restarted._host_index._path).fenced_launch("s1", orphan, replacement=other)

    with pytest.raises(LaunchFencePendingError) as refused:
        restarted._reap_host_record(orphan, "no adoptable session on reattach")

    assert refused.value.replaced
    assert not is_retiring(HostIndex(restarted._host_index._path).get("s1"))
    assert restarted._container_lock_sessions == {}
    assert restarted._codespace_lock_sessions == {}
    assert _cli(locks, key) == "held"


@pytest.mark.asyncio
@pytest.mark.parametrize(("make", "key", "kind"), _VENUES)
async def test_a_resume_finishing_another_writers_retirement_reserves_its_venue(
    restarted: Any, locks: Path, far_side: dict[str, Any],  # noqa: F811
    make: Any, key: str, kind: str,
) -> None:
    from agent_bridge.session_host_launch_fence import LaunchFencePendingError
    from agent_bridge.session_launch_lock import launch_lock_scope

    _venue_session(restarted, kind)
    session = restarted._sessions["s1"]
    # Marked by another writer after this daemon's startup passes ran.
    restarted._host_index.register(make())
    far_side["state"] = "pending"

    async with launch_lock_scope(session):
        with pytest.raises(LaunchFencePendingError, match="exit"):
            await restarted._admit_relaunch(session)
    assert _cli(locks, key) == "busy"
    with pytest.raises(RuntimeError, match="already owned by bridge session s1"):
        _competing_session(restarted, kind)

    far_side["state"] = "gone"
    async with launch_lock_scope(session):
        assert await restarted._admit_relaunch(session) is None
    assert restarted._host_index.get("s1") is None
    assert _cli(locks, key) == "held"


@pytest.mark.asyncio
async def test_no_reservation_for_mesh_ssh_or_a_retained_launch(
    restarted: Any, locks: Path, far_side: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restarted._host_index.register(_retiring(_record(
        session_id="mesh", boundary="ssh", endpoint={"kind": "ssh", "host_alias": "m"},
    )))
    restarted._host_index.register(_codespace())
    monkeypatch.setattr(restarted._db, "retained_recovery_held", lambda sid: sid == "s1")

    assert restarted._reserve_retiring_targets() == 0
    await restarted._finish_interrupted_retirements()

    assert restarted._codespace_lock_sessions == {}
    assert restarted._container_lock_sessions == {}
    assert _cli(locks, "cs-one") == "held"


@pytest.mark.asyncio
async def test_a_live_competitor_keeps_its_lock_and_the_stop_still_runs(
    restarted: Any, locks: Path, far_side: dict[str, Any],  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    holder = subprocess.Popen(
        [sys.executable, "-c", _CLI, "cs-one", "copilot", str(locks), "hold"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        restarted._host_index.register(_codespace())

        with caplog.at_level(logging.WARNING):
            assert restarted._reserve_retiring_targets() == 0
            assert await restarted._finish_interrupted_retirements() == 0
        refusals = [r for r in caplog.records if "cannot reserve codespace" in r.getMessage()]
        assert len(refusals) == 1
        assert restarted._codespace_lock_sessions == {}

        assert await restarted.retry_remote_retirements() == 1
        await _settle(restarted)
        assert restarted._host_index.get("s1") is None
        assert len(far_side["commands"]) == 1
    finally:
        holder.communicate(input="", timeout=60)
    assert _cli(locks, "cs-one") == "held"



@pytest.mark.asyncio
async def test_daemon_startup_reserves_before_a_stalled_reattach(
    tmp_path: Path, locks: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import app as app_module
    from agent_bridge.agent_registry_resolver import AgentResolver
    from agent_bridge.models import ServiceConfig
    from agent_bridge.session_host.host_index import HostIndex
    from agent_bridge.session_manager import SessionManager

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_BRIDGE_SELF_RETIRE", "0")
    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "absent.yaml"))
    monkeypatch.setattr(app_module, "daemon_resolver", lambda _cfg: AgentResolver({}, {}))
    monkeypatch.setattr(app_module, "start_agent_roster_cache", AsyncMock())
    monkeypatch.setattr(app_module, "stop_agent_roster_cache", AsyncMock())
    monkeypatch.setattr(app_module, "start_worktree_cache", lambda *_a: None)
    monkeypatch.setattr(app_module, "stop_worktree_cache", AsyncMock())
    monkeypatch.setattr(app_module, "_start_credential_relay", AsyncMock(return_value=None))
    monkeypatch.setattr(app_module, "shutdown_ssh", AsyncMock())
    monkeypatch.setattr(SessionManager, "sweep_stranded_hosts", AsyncMock(return_value=0))
    stalled = asyncio.Event()

    async def reattach(_self: SessionManager, **_kwargs: Any) -> int:
        await stalled.wait()  # an unreachable venue stalls far-side recovery
        return 0

    monkeypatch.setattr(SessionManager, "reattach_session_hosts", reattach)
    assert _cli(locks, "container:box", op="session-host", mode="crash") == "held"
    HostIndex.provision_root(tmp_path / "hosts")
    HostIndex(tmp_path / "hosts" / "index.json").register(_container())
    app = app_module.create_app(
        config=ServiceConfig(port=0, db_path=str(tmp_path / "bridge.db"),
                             enable_credential_relay=False),
        token="synthetic",
    )
    async with app.router.lifespan_context(app):
        assert app.state.session_manager._container_lock_sessions == {"s1": "box"}
        assert _cli(locks, "container:box") == "busy"
        stalled.set()
