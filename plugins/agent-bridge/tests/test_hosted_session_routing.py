"""Session start runs a same-machine command agent under a local Session Host.

An unelevated local provider command's prepared transport becomes a local
Session Host's child instead of a bridge-owned process. SSH, elevated and
agent-containers targets keep their existing path until each reaches its own
Session Host (on the target machine, elevated, or inside the member). These
tests pin that routing and the custody rules around the hosted launch.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge import hosted_cleanup_pending, hosted_transport_launch, hosted_transport_prepare, local_retirement_evidence
from agent_bridge.connect import CleanupPendingConnectError
from agent_bridge.hosted_cleanup_pending import HostedCleanupPendingError
from agent_bridge.hosted_transport_launch import HostedLaunchCustody
from agent_bridge.hosted_transport_prepare import HostedLaunch
from agent_bridge.session_host import index_writer
from agent_bridge.session_host.host_index import HostIndex, HostRecord
from agent_bridge.session_host.local_spawner import LocalSpawner
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

OpenSession = Callable[[Any, dict[str, Any]], Awaitable[tuple[Any, str]]]


@pytest.fixture
def admitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from repository_policy import require_agent_hosting

    guest = tmp_path / "policy-checkout"
    (guest / ".git").mkdir(parents=True)

    async def query(_target: SpawnTarget, *, operation: str) -> dict[str, Any]:
        return {**require_agent_hosting(guest, operation=operation).to_dict(), "allowed": True}

    monkeypatch.setattr("agent_bridge.provider_hosting.query_provider_policy", query)
    monkeypatch.setattr("agent_bridge.hosting_policy.query_ssh_policy", query)


def _events(session: Session) -> list[str]:
    assert session.event_log is not None
    return [e.event for e in session.event_log.get_events()]


@pytest.mark.usefixtures("admitted")
@pytest.mark.asyncio
async def test_start_hosts_a_local_command_transport(
    session_manager: SessionManager, mock_acp_client: MagicMock, hosted_acp_open: OpenSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared: list[SpawnTarget] = []

    async def prepare(launched: SpawnTarget, **_kwargs: Any) -> HostedLaunch:
        prepared.append(launched)
        return HostedLaunch(argv=["transport"], policy_checked=True)

    connects: list[dict[str, Any]] = []

    async def connect(
        self: SessionManager, _target: SpawnTarget, **kwargs: Any,
    ) -> tuple[Any, str]:
        connects.append(kwargs)
        return await hosted_acp_open(mock_acp_client, kwargs)

    never = AsyncMock(side_effect=AssertionError("process-owned ACP transport"))
    monkeypatch.setattr("agent_bridge.hosted_transport_prepare.prepare_hosted_launch", prepare)
    monkeypatch.setattr(SessionManager, "_connect_via_session_host", connect)
    monkeypatch.setattr("agent_bridge.session_manager.spawn", never)

    session = await session_manager.start_session(
        SpawnTarget(type="command", spawn_command=["provider", "--stdio"]), agent_name="provider",
    )

    assert session.status is SessionStatus.IDLE
    never.assert_not_awaited()
    assert [t.spawn_command for t in prepared] == [["provider", "--stdio"]]
    assert [isinstance(c["spawner"], HostedLaunchCustody) for c in connects] == [True]
    assert connects[0]["hosted_launch"].argv == ["transport"]
    mock_acp_client.new_session.assert_awaited_once()


class _ProcessOwned(Exception):
    """The sentinel a process-owned spawn raises (start records it as a failure)."""


@pytest.mark.usefixtures("admitted")
@pytest.mark.asyncio
@pytest.mark.parametrize("target", [
    SpawnTarget(type="ssh", host="mesh-host"),
    SpawnTarget(type="command", spawn_command=["sudo", "-A", "provider"], elevated=True),
    SpawnTarget(type="command", spawn_command=["sudo", "-A", "provider"]),
    SpawnTarget(type="command", spawn_command=["env", "X=1", "gsudo.exe", "provider"]),
    SpawnTarget(type="command", spawn_command=["member", "exec"],
                venue={"kind": "container", "provider": "agent-containers"}),
], ids=["ssh", "elevated", "sudo-wrapped", "env-gsudo-wrapped", "agent-containers"])
async def test_targets_without_a_local_host_keep_their_existing_path(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch, target: SpawnTarget,
) -> None:
    """Never under a local Host: each waits for its own Session Host."""
    prepare = AsyncMock(side_effect=AssertionError("hosted under a local Session Host"))
    spawn = AsyncMock(side_effect=_ProcessOwned())
    monkeypatch.setattr("agent_bridge.hosted_transport_prepare.prepare_hosted_launch", prepare)
    monkeypatch.setattr("agent_bridge.session_manager.spawn", spawn)

    session = await session_manager.start_session(target, agent_name="agent")

    prepare.assert_not_awaited()
    spawn.assert_awaited_once()
    assert session.status is SessionStatus.FAILED


@pytest.mark.usefixtures("admitted")
@pytest.mark.asyncio
async def test_a_refused_hosting_check_stops_the_start_without_a_host(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from repository_policy import AgentHostingError

    prepare = AsyncMock(side_effect=AgentHostingError("not hostable here"))
    connect = AsyncMock(side_effect=AssertionError("launched after a refusal"))
    monkeypatch.setattr("agent_bridge.hosted_transport_prepare.prepare_hosted_launch", prepare)
    monkeypatch.setattr(SessionManager, "_connect_via_session_host", connect)

    with pytest.raises(AgentHostingError):
        await session_manager.start_session(
            SpawnTarget(type="command", spawn_command=["provider"]), agent_name="a",
        )

    connect.assert_not_awaited()
    session = next(iter(session_manager._sessions.values()))
    assert session.status is SessionStatus.STOPPED
    assert "launch_refused" in _events(session)
    assert "failed_launch_cleanup" not in _events(session)


@pytest.mark.usefixtures("admitted")
@pytest.mark.asyncio
async def test_a_failed_hosted_start_reaps_its_host_and_records_the_cleanup(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reaped: list[str] = []

    async def spawn(self: HostedLaunchCustody, _child_argv: list[str], **_kwargs: Any) -> Any:
        self.spawned = SimpleNamespace(  # type: ignore[assignment]
            local_port=1, host_pid=0, child_pid=0, nonce="nonce", boundary="local",
            protocol_version=1, state_file="", aclose=AsyncMock(),
        )
        return self.spawned

    async def reap(self: HostedLaunchCustody, _manager: Any, session_id: str, _reason: str) -> Any:
        if self.spawned is None:
            return None
        if self.reaped is None:
            reaped.append(session_id)
            self.reaped = {"pid": 4242, "host_pid": 4243, "reaped": True}
        return self.reaped

    monkeypatch.setattr(HostedLaunchCustody, "spawn", spawn)
    monkeypatch.setattr(HostedLaunchCustody, "reap", reap)
    monkeypatch.setattr(
        "agent_bridge.session_host.client.SessionHostClient.connect",
        AsyncMock(side_effect=ConnectionRefusedError("host gone")),
    )
    monkeypatch.setattr(
        "agent_bridge.session_manager.spawn",
        AsyncMock(side_effect=AssertionError("process-owned")),
    )

    session = await session_manager.start_session(
        SpawnTarget(type="command", spawn_command=["provider"]), agent_name="a",
    )

    assert reaped == [session.session_id]
    assert session.status is SessionStatus.FAILED
    assert session.event_log is not None
    cleanup = [
        e.data for e in session.event_log.get_events() if e.event == "failed_launch_cleanup"
    ]
    assert cleanup == [{"pid": 4242, "reaped": True}]


def _hosted_record(sid: str, **extra: Any) -> HostRecord:
    return HostRecord(
        session_id=sid, port=5555, host_pid=4243, child_pid=4242, nonce="launch-1",
        boundary="local", created_at=100.0, endpoint={}, extra={"hosted_transport": True, **extra},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["row", "ledger", "guard", "writer-ledger", "writer-index"])
async def test_real_stderr_preparation_rechecks_before_underlying_spawn(
    session_manager: SessionManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    sid = "s1"
    monkeypatch.setattr(hosted_cleanup_pending, "_directory", lambda: tmp_path / "ledger")
    monkeypatch.setattr(local_retirement_evidence, "_empty_slot_guards", {})
    local_retirement_evidence.keep_empty_slot_guard(sid)
    original = local_retirement_evidence.empty_slot_guard(sid)
    root = tmp_path / "hosts"
    HostIndex.provision_root(root)
    index = HostIndex(root / "index.json")
    session_manager._host_index = index
    loop = asyncio.get_running_loop()
    replacement = _hosted_record(sid)
    launches = AsyncMock(side_effect=AssertionError("underlying spawner must not start"))
    monkeypatch.setattr(LocalSpawner, "spawn", launches)
    monkeypatch.setattr(hosted_cleanup_pending, "exited", lambda *_: False)
    monkeypatch.setattr("agent_bridge.config.config_dir", lambda: tmp_path)
    new_log = hosted_transport_launch._new_stderr_log
    stderr_ready = False
    outcome = index_writer.index_job_outcome

    def replace_guard() -> None:
        local_retirement_evidence.settle_empty_slot_guard(sid, original)
        local_retirement_evidence.keep_empty_slot_guard(sid)

    def prepare_log(session_id: str, index_path: str | None) -> str:
        nonlocal stderr_ready
        log = new_log(session_id, index_path)
        if change == "row":
            index.register(replacement)
        elif change == "ledger":
            hosted_cleanup_pending.record_incomplete_index(sid, "replacement", (123, None), (124, None), None)
        elif change == "guard":
            loop.call_soon_threadsafe(replace_guard)
        stderr_ready = True
        return log

    async def writer(job: index_writer.IndexJob | index_writer.LedgerJob) -> tuple[asyncio.Future[Any], bool]:
        stopped = (
            (change == "writer-ledger" and job.op == "sweep")
            or (change == "writer-index" and job.op == "admit")
        )
        if stderr_ready and stopped:
            cancelled = asyncio.get_running_loop().create_future()
            cancelled.cancel()
            return cancelled, False
        return await outcome(job)

    monkeypatch.setattr(hosted_transport_launch, "_new_stderr_log", prepare_log)
    monkeypatch.setattr(index_writer, "index_job_outcome", writer)
    session = Session(sid, "fixture", SpawnTarget(type="command", spawn_command=["provider"], cwd=str(tmp_path)))
    with pytest.raises(CleanupPendingConnectError) as raised:
        await session_manager._connect_owned_host(
            session, hosted=HostedLaunch(argv=["provider"], policy_checked=True),
            on_acp_event=None, permission_callback=None,
        )
    launches.assert_not_awaited()
    assert not raised.value.retryable
    assert index.get(sid) == (replacement if change == "row" else None)
    assert (local_retirement_evidence.empty_slot_guard(sid) is original) is (change != "guard")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["ledger", "index", "preparation", "final-ledger", "final-index"])
async def test_hosted_connector_refuses_holder_arriving_before_local_spawn(
    session_manager: SessionManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    sid = "s1"
    monkeypatch.setattr(hosted_cleanup_pending, "_directory", lambda: tmp_path / "ledger")
    target = SpawnTarget(type="command", spawn_command=["provider"], cwd=str(tmp_path))
    session = Session(sid, "fixture", target)
    holder = SimpleNamespace(reaped=None, reap=AsyncMock())
    prepared = False
    spawn = AsyncMock(side_effect=AssertionError("a replacement holder must block spawn"))
    monkeypatch.setattr(HostedLaunchCustody, "spawn", spawn)

    async def ledger_read(_sid: str) -> None:
        if boundary == ("final-ledger" if prepared else "ledger"):
            monkeypatch.setitem(hosted_transport_prepare._UNSETTLED, sid, holder)

    async def index_read(_sid: str) -> Any:
        if boundary == ("final-index" if prepared else "index"):
            monkeypatch.setitem(hosted_transport_prepare._UNSETTLED, sid, holder)
        return None

    async def prepare(_target: SpawnTarget, **_kwargs: Any) -> HostedLaunch:
        nonlocal prepared
        prepared = True
        if boundary == "preparation":
            monkeypatch.setitem(hosted_transport_prepare._UNSETTLED, sid, holder)
        return HostedLaunch(argv=["provider"], policy_checked=True)

    monkeypatch.setattr(hosted_cleanup_pending, "require_settled_async", ledger_read)
    monkeypatch.setattr(session_manager, "_admitted_record_off_loop", index_read)
    monkeypatch.setattr(hosted_transport_prepare, "prepare_hosted_launch", prepare)
    refusal = CleanupPendingConnectError if boundary in ("preparation", "final-ledger", "final-index") else HostedCleanupPendingError
    with pytest.raises(refusal):
        await session_manager._connect_owned_host(session, on_acp_event=None, permission_callback=None)
    assert hosted_transport_prepare._UNSETTLED[sid] is holder
    spawn.assert_not_awaited()
    holder.reap.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_launch_over_a_retiring_record_is_refused(
    session_manager: SessionManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_manager._host_index = HostIndex(tmp_path / "hosts.json")
    session_manager._host_index.register(_hosted_record("s1", retiring=True))
    prepare = AsyncMock(side_effect=AssertionError("prepared beside a stopping Host"))
    monkeypatch.setattr("agent_bridge.hosted_transport_prepare.prepare_hosted_launch", prepare)
    session = Session("s1", "s", SpawnTarget(type="command", spawn_command=["provider"]))

    with pytest.raises(HostedCleanupPendingError):
        await session_manager._connect_owned_host(
            session, on_acp_event=None, permission_callback=None,
        )

    prepare.assert_not_awaited()
    assert session_manager._host_index.get("s1") is not None


@pytest.mark.asyncio
async def test_a_launch_reads_another_writers_retiring_marker_strictly(
    session_manager: SessionManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "hosts.json"
    session_manager._host_index = HostIndex(path)
    session_manager._host_index.register(_hosted_record("s1"))
    other = HostIndex(path)
    current = other.admit("s1")
    assert current is not None
    other.fenced_launch(
        "s1", current, replacement=replace(current, extra={**current.extra, "retiring": True}),
    )
    prepare = AsyncMock(side_effect=AssertionError("prepared beside a stopping Host"))
    monkeypatch.setattr("agent_bridge.hosted_transport_prepare.prepare_hosted_launch", prepare)
    session = Session("s1", "s", SpawnTarget(type="command", spawn_command=["provider"]))

    with pytest.raises(HostedCleanupPendingError):
        await session_manager._connect_owned_host(
            session, on_acp_event=None, permission_callback=None,
        )

    prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_launch_over_an_unreadable_index_is_refused_pending(
    session_manager: SessionManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_host_launch_fence import LaunchFencePendingError

    path = tmp_path / "hosts.json"
    session_manager._host_index = HostIndex(path)
    session_manager._host_index.register(_hosted_record("s1"))
    path.write_text("{not json", encoding="utf-8")
    prepare = AsyncMock(side_effect=AssertionError("prepared over an unreadable index"))
    monkeypatch.setattr("agent_bridge.hosted_transport_prepare.prepare_hosted_launch", prepare)
    session = Session("s1", "s", SpawnTarget(type="command", spawn_command=["provider"]))

    with pytest.raises(LaunchFencePendingError):
        await session_manager._connect_owned_host(
            session, on_acp_event=None, permission_callback=None,
        )

    prepare.assert_not_awaited()
