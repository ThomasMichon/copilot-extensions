"""The original local launcher owns an ACP Host until durable registration."""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_bridge import hosted_cleanup_pending
from agent_bridge.db import Database
from agent_bridge.hosted_transport_launch import HostedLaunchCustody
from agent_bridge.hosted_transport_prepare import _HostedTransportMixin
from agent_bridge.session_host import startup_index
from agent_bridge.session_host.host_index import HostIndex
from agent_bridge.session_host.host_record import HostRecord, is_retiring
from agent_bridge.session_host.index_writer import IndexJob
from agent_bridge.session_host.local_spawner import LocalSpawner
from agent_bridge.session_host.pinned_host import PinnedSpawnedHost
from agent_bridge.session_manager import SessionManager
from agent_remote_driver import winjob
from agent_remote_driver.session_host import host_custody
from agent_remote_driver.session_host import host_shutdown
from agent_remote_driver.session_host import launcher
from agent_remote_driver.session_host import startup_admission
from agent_remote_driver.session_host.launcher import HostHandle, launch_session_host
from agent_remote_driver.session_host.startup_admission import (
    StartupHandoff, finish_host_tasks, wait_for_startup_abandonment, write_startup_commit,
)


def _record(
    *, nonce: str = "fixture-launch", host_start: str | None = "fixture-host",
    child_start: str | None = "fixture-child",
) -> HostRecord:
    return HostRecord("fixture", 1, 10, 11, nonce=nonce, extra={
        "hosted_transport": "command",
        "host_process_start": host_start,
        "child_process_start": child_start,
    })


@pytest.mark.asyncio
async def test_only_the_original_indexed_host_commits_the_startup_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned = PinnedSpawnedHost(
        local_port=1, nonce="fixture-launch", host_pid=10, child_pid=11, protocol_version=1,
        host_start="fixture-host", child_start="fixture-child",
    )
    spawn = AsyncMock(return_value=spawned)
    monkeypatch.setattr(LocalSpawner, "spawn", spawn)
    custody = HostedLaunchCustody()
    await custody.spawn(["fixture-command"])
    invocation = spawn.await_args
    assert invocation is not None
    handoff = invocation.kwargs["startup_handoff"]
    try:
        for record in (
            _record(nonce="replacement"), _record(host_start=None), _record(child_start=None),
            _record(host_start="wrong-host"), _record(child_start="wrong-child"),
        ):
            with pytest.raises(RuntimeError, match="creation-pinned"):
                custody.registration_writer(record)
        assert custody.registration_writer(_record()) == handoff.writer
        custody.registered()
        assert handoff.reader is None
    finally:
        handoff.close()


@pytest.mark.parametrize(
    "failure", ["first-write", "before-byte", "final-write", None],
    ids=["no durable record", "indexed without byte", "byte without publication", "completed"],
)
def test_interrupted_hosted_registration_is_never_adoptable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None,
) -> None:
    HostIndex.provision_root(tmp_path / "hosts")
    index_path = tmp_path / "hosts" / "index.json"
    index = HostIndex(index_path)
    record = _record()
    flush = index._flush
    phases: list[str] = []

    def flush_index(
        records: dict[str, HostRecord] | None = None, *,
        undecodable: dict[str, object] | None = None, durable: bool = False,
    ) -> None:
        assert durable
        assert records is not None
        phase = "first-write" if is_retiring(records[record.session_id]) else "final-write"
        phases.append(phase)
        if phase == failure:
            raise OSError(phase)
        flush(records, undecodable=undecodable, durable=durable)

    def commit_pipe(writer: int) -> None:
        phases.append("before-byte")
        assert is_retiring(HostIndex(index_path).get(record.session_id))
        if failure == "before-byte":
            raise OSError(failure)
        write_startup_commit(writer)

    monkeypatch.setattr(index, "_flush", flush_index)
    monkeypatch.setattr(startup_index, "write_startup_commit", commit_pipe)
    handoff = StartupHandoff()
    assert handoff.reader is not None
    with os.fdopen(os.dup(handoff.reader), "rb") as reader:
        try:
            if failure is not None:
                expected = "publication is unconfirmed" if failure == "final-write" else failure
                with pytest.raises(OSError, match=expected):
                    index.register_hosted_startup(record, handoff.writer)
            else:
                index.register_hosted_startup(record, handoff.writer)
        finally:
            handoff.close()
        assert reader.read() == (b"\x01" if failure in {"final-write", None} else b"")
    phases_expected = ["first-write", "before-byte", "final-write"]
    assert phases == (phases_expected if failure is None else phases_expected[:phases_expected.index(failure) + 1])
    recovered = HostIndex(index_path).admit(record.session_id)
    if failure == "first-write":
        assert recovered is None
    else:
        assert recovered is not None
        assert is_retiring(recovered) is (failure is not None)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="POSIX directory fsync publication fault")
@pytest.mark.parametrize("failure", ["fsync", "unlock"])
async def test_post_replace_error_preserves_index_ownership_without_startup_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    root = tmp_path / "hosts"
    HostIndex.provision_root(root)
    index_path = root / "index.json"
    index, record = HostIndex(index_path), _record()
    real_sync = os.fsync
    directory_sync = 0

    def fail_final_directory_sync(descriptor: int) -> None:
        nonlocal directory_sync
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            directory_sync += 1
            if directory_sync == 2:
                raise OSError("fixture directory fsync failed after replacement")
        real_sync(descriptor)

    if failure == "fsync":
        monkeypatch.setattr(os, "fsync", fail_final_directory_sync)
    else:
        locked = index._locked_index

        @contextmanager
        def fail_after_unlock(*, create_parent: bool = True) -> Iterator[None]:
            with locked(create_parent=create_parent):
                yield
            raise OSError("fixture index lock release failed after replacement")

        monkeypatch.setattr(index, "_locked_index", fail_after_unlock)
    spawned = PinnedSpawnedHost(
        local_port=1, nonce=record.nonce, host_pid=10, child_pid=11, protocol_version=1,
        host_start="fixture-host", child_start="fixture-child",
    )
    spawn = AsyncMock(return_value=spawned)
    monkeypatch.setattr(LocalSpawner, "spawn", spawn)
    monkeypatch.setattr(
        "agent_bridge.hosted_transport_launch.retire_launch",
        lambda *_a, **_kw: pytest.fail("startup rollback tried to retire the published Host"),
    )
    custody = HostedLaunchCustody()
    await custody.spawn(["fixture-command"])
    writer = custody.registration_writer(record)
    assert writer is not None
    job = IndexJob(index, "register_hosted_startup", (record, writer))
    with pytest.raises(startup_index.StartupPublicationUnconfirmed):
        await startup_index.finish_startup_registration(custody, job)
    assert custody.startup_recovery_owns
    visible = HostIndex(index_path).admit(record.session_id)
    assert visible == record and not is_retiring(visible)
    assert await custody.reap(None, record.session_id, "startup failed") is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_cancelled_caller_defers_after_successful_index_job(monkeypatch: pytest.MonkeyPatch) -> None:
    async def completed(job: IndexJob) -> tuple[asyncio.Future[None], bool]:
        result: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        result.set_result(None)
        return result, True

    monkeypatch.setattr("agent_bridge.session_host.index_writer.index_job_outcome", completed)
    custody = HostedLaunchCustody()
    with pytest.raises(asyncio.CancelledError):
        await startup_index.finish_startup_registration(custody, IndexJob(None, "register_hosted_startup"))
    assert custody.startup_recovery_owns


@pytest.mark.asyncio
async def test_an_adoptable_host_fences_another_start(monkeypatch: pytest.MonkeyPatch) -> None:
    admitted = AsyncMock(return_value=_record())
    manager: Any = SimpleNamespace(_admitted_record_off_loop=admitted)
    monkeypatch.setattr(hosted_cleanup_pending, "require_settled_async", AsyncMock())
    session: Any = SimpleNamespace(session_id="new-hosted-fixture")
    with pytest.raises(hosted_cleanup_pending.HostedCleanupPendingError):
        await _HostedTransportMixin._connect_owned_host(
            manager, session, on_acp_event=None, permission_callback=None,
        )
    admitted.assert_awaited_once_with(session.session_id)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX owner process group")
@pytest.mark.parametrize("outcome", ["native-exit", "committed", "reader-failure"])
async def test_child_exit_before_launcher_decision(
    monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    committed = outcome == "committed"
    group_members = {"provider", "provider-worker"}
    group_signals: list[tuple[int, int]] = []

    def signal_group(group: int, signum: int) -> None:
        group_signals.append((group, signum))
        group_members.clear()

    monkeypatch.setattr(os, "killpg", signal_group)
    monkeypatch.setattr(host_custody, "is_group_leader", lambda: True)
    monkeypatch.setattr(host_custody, "_arm_exit_deadline", lambda _: None)
    child = SimpleNamespace(returncode=None, kill=lambda: group_members.discard("provider"))
    host = SimpleNamespace(close=AsyncMock())
    stop, uninstall, owner_stop = host_custody.owner_stop_handler(host, child)
    handoff = StartupHandoff()
    assert handoff.reader is not None
    server = asyncio.create_task(asyncio.Event().wait())
    exited = asyncio.Event()
    async def protocol_reader() -> None:
        await exited.wait()
        if outcome == "reader-failure":
            raise ValueError("fixture ACP reader failed with the child still alive")

    child_task = asyncio.create_task(protocol_reader())
    try:
        with os.fdopen(os.dup(handoff.reader), "rb") as reader:
            startup = asyncio.create_task(wait_for_startup_abandonment(reader.fileno(), stop=stop))
            if committed:
                handoff.commit()
                assert await startup
            finished = asyncio.create_task(finish_host_tasks(
                server, child_task, host=host, startup=startup, owner_stop=owner_stop, stop=stop, native_child=child,
            ))
            if outcome != "reader-failure":
                child.returncode = 0
            exited.set()
            await asyncio.wait_for(finished, 2)
            if not committed:
                assert handoff.writer >= 0
                startup.cancel()
                await asyncio.gather(startup, return_exceptions=True)
        assert group_signals == ([] if committed else [(0, signal.SIGTERM)])
        assert host.close.await_count == (0 if committed else 1)
        assert group_members == ({"provider", "provider-worker"} if committed else set())
    finally:
        handoff.close()
        uninstall()
        server.cancel()
        await asyncio.gather(server, child_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_unobserved_commit_does_not_skip_drain_on_same_wakeup() -> None:
    exit_child, commit = asyncio.Event(), asyncio.Event()
    native_child = SimpleNamespace(returncode=None)
    server = asyncio.create_task(asyncio.Event().wait())
    child_task = asyncio.create_task(exit_child.wait())

    async def committed() -> bool:
        await commit.wait()
        return True

    startup = asyncio.create_task(committed())
    owner_stop: asyncio.Future[asyncio.Task[None]] = asyncio.get_running_loop().create_future()
    drained = AsyncMock()
    finished = asyncio.create_task(finish_host_tasks(
        server, child_task, host=SimpleNamespace(closing=False), startup=startup,
        owner_stop=owner_stop, stop=lambda: asyncio.create_task(drained()), native_child=native_child,
    ))
    try:
        await asyncio.sleep(0)
        native_child.returncode = 0
        exit_child.set()
        commit.set()
        await asyncio.wait_for(finished, 2)
        assert startup.result()
        drained.assert_awaited_once()
    finally:
        server.cancel()
        await asyncio.gather(server, child_task, startup, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("swapped", [False, True])
@pytest.mark.parametrize("periodic", [False, True])
async def test_failed_first_handoff_recovery_does_not_adopt_or_reap_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swapped: bool, periodic: bool,
) -> None:
    db = Database(tmp_path / "sessions.db")
    record = _record()
    record.extra["hosted_startup_handoff"] = True
    db.create_session(record.session_id, "fixture", None, None, "command", "failed", time.time())
    manager = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
    index = manager._host_index
    assert index is not None
    index.register(record)
    replacement = _record(nonce="fixture-replacement")

    def scan() -> list[HostRecord]:
        return [record]

    original_claim = index.recover_dead_claim

    def claim(*args: Any, **kwargs: Any) -> HostRecord:
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        if swapped:
            index.register(replacement)
        claimed = original_claim(*args, **kwargs)
        assert isinstance(claimed, HostRecord)
        return claimed

    monkeypatch.setattr(manager, "_prune_dead_hosts", lambda: None)
    monkeypatch.setattr(manager, "_live_host_records", scan)
    monkeypatch.setattr(index, "recover_dead_claim", claim)
    reap = AsyncMock(return_value=True)
    attach = AsyncMock(side_effect=AssertionError("failed first start cannot be adopted"))
    monkeypatch.setattr(manager, "_reap_if_current", reap)
    monkeypatch.setattr(manager, "_reattach_one", attach)
    assert await manager.reattach_session_hosts(claim_hosts=False) == 0
    reap.assert_not_awaited()
    if periodic:
        await manager.sweep_stranded_hosts()
    else:
        assert await manager.reattach_session_hosts(claim_hosts=True) == 0
    await manager._hosted_reap_tasks[record.session_id][0]
    if swapped:
        reap.assert_not_awaited()
        assert index.admit(record.session_id) == replacement
    else:
        claimed = index.admit(record.session_id)
        assert claimed is not None and claimed.owner_generation == manager._generation_id
        reap.assert_awaited_once_with(claimed, "failed hosted startup has no ACP identity")
    attach.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["darwin", "win32"])
async def test_startup_pipe_refuses_a_platform_without_tree_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str,
) -> None:
    monkeypatch.setattr(launcher, "_require_receiving_policy", lambda *args: None)
    monkeypatch.setattr(startup_admission, "sys", SimpleNamespace(platform=platform))
    job_requests: list[bool] = []

    def deny_job(allow_breakaway: bool) -> bool:
        job_requests.append(allow_breakaway)
        return False

    monkeypatch.setattr(winjob, "setup_kill_on_close_job", deny_job)
    spawn = AsyncMock(side_effect=AssertionError("startup must refuse before exec"))
    monkeypatch.setattr(launcher, "_spawn_child", spawn)
    state = tmp_path / "host.json"
    with pytest.raises(RuntimeError, match="requires owned descendant cleanup"):
        await launcher.run_host(["fixture-command"], state_file=str(state), startup_commit_pipe=True)
    spawn.assert_not_awaited()
    assert not state.exists()
    assert job_requests == ([False] if platform == "win32" else [])


@pytest.mark.skipif(sys.platform != "linux", reason="Linux descendant custody")
@pytest.mark.asyncio
@pytest.mark.parametrize("denied", ["enumeration", "pidfd open", "pidfd signal"])
async def test_startup_pipe_refuses_unavailable_pinned_drain_before_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, denied: str,
) -> None:
    monkeypatch.setattr(launcher, "_require_receiving_policy", lambda *args: None)
    monkeypatch.setattr(launcher, "apply_host_survival", lambda: None)
    monkeypatch.setattr(host_shutdown, "set_child_subreaper", lambda: True)
    monkeypatch.setattr(host_shutdown, "list_children", lambda: None if denied == "enumeration" else set())
    monkeypatch.setattr(host_shutdown, "_stat_parent", lambda pid: os.getppid())
    spawn = AsyncMock(side_effect=AssertionError("startup must refuse before exec"))
    monkeypatch.setattr(launcher, "_spawn_child", spawn)
    descriptors: list[int] = []

    def open_probe(pid: int) -> int:
        assert pid == os.getpid()
        if denied == "pidfd open":
            raise PermissionError("pidfd open denied")
        fd = os.open(tmp_path, os.O_RDONLY)
        descriptors.append(fd)
        return fd

    def signal_probe(fd: int, number: int) -> None:
        assert fd == descriptors[0] and number == 0
        raise PermissionError("pidfd signaling denied")

    monkeypatch.setattr(host_shutdown, "open_pidfd", open_probe)
    monkeypatch.setattr(host_shutdown, "send_pidfd_signal", signal_probe)
    state = tmp_path / "host.json"
    with pytest.raises(RuntimeError, match="pinned descendant drain is unavailable"):
        await launcher.run_host(["fixture-command"], state_file=str(state), startup_commit_pipe=True)
    spawn.assert_not_awaited()
    assert not state.exists()
    if denied == "pidfd signal":
        assert len(descriptors) == 1
        with pytest.raises(OSError):
            os.fstat(descriptors[0])
    else:
        assert not descriptors


@pytest.mark.skipif(sys.platform != "linux", reason="native POSIX process custody")
@pytest.mark.parametrize("decision", [
    "bridge lost", "durably indexed", "explicit rollback", "child exits with inherited stdout",
    "bridge lost with stubborn worker",
])
def test_real_host_startup_lifetime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / ".git").mkdir(parents=True)
    config = workspace / ".copilot-extensions" / "agent-worktrees" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("expose_agent: true\n", encoding="utf-8")
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1")
    diagnostics: list[launcher._CrashTailCapture] = []

    class Capture(launcher._CrashTailCapture):
        def __init__(self, stream: Any) -> None:
            super().__init__(stream)
            diagnostics.append(self)

    monkeypatch.setattr(launcher, "_CrashTailCapture", Capture)
    release = tmp_path / "child-release"
    worker_ready = tmp_path / "worker-ready"
    worker_release = tmp_path / "worker-release"
    child = (
        "import sys,time; from pathlib import Path\n"
        "while not Path(sys.argv[1]).exists(): time.sleep(.02)\n"
    )
    args = [sys.executable, "-c", child, str(release)]
    if decision in {"child exits with inherited stdout", "bridge lost with stubborn worker"}:
        args = [
            sys.executable, "-c",
            "import subprocess,sys,time; from pathlib import Path\n"
            "subprocess.Popen([sys.executable,'-c',"
            "'import os,signal,time,sys; from pathlib import Path\\n'"
            "'signal.signal(signal.SIGTERM,signal.SIG_IGN)\\n'"
            "'Path(sys.argv[1]).write_text(str(os.getpid()))\\n'"
            "'for i in range(500):\\n'"
            "' if Path(sys.argv[2]).exists(): break\\n'"
            "' time.sleep(.02)\\n',sys.argv[2],sys.argv[3]])\n"
            "while not Path(sys.argv[1]).exists(): time.sleep(.02)\n",
            str(release), str(worker_ready), str(worker_release),
        ]
    handoff = StartupHandoff()
    handle: HostHandle | None = None
    try:
        handle = launch_session_host(
            args, cwd=str(workspace),
            state_dir=tmp_path / "hosts", ready_timeout=15, startup_handoff=handoff,
        )
        assert handle.host_start and handle.child_start
        if decision == "durably indexed":
            handoff.commit()
            with pytest.raises(subprocess.TimeoutExpired):
                handle.proc.wait(timeout=0.3)
            release.touch()
        elif decision == "bridge lost":
            handoff.close()
        elif decision == "child exits with inherited stdout":
            deadline = time.monotonic() + 5
            while not worker_ready.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert worker_ready.exists()
            release.touch()
        elif decision == "bridge lost with stubborn worker":
            deadline = time.monotonic() + 5
            while not worker_ready.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert worker_ready.exists()
            handoff.close()
        else:
            handle.proc.terminate()
        code = handle.proc.wait(timeout=3 if decision in {"explicit rollback", "child exits with inherited stdout"} else 10)
        diagnostics[0].wait_until_drained()
        assert code == 0, diagnostics[0].tail_text()
        if decision in {"explicit rollback", "child exits with inherited stdout"}:
            assert handoff.writer >= 0
        assert hosted_cleanup_pending.exited(handle.child_pid, handle.child_start)
        if worker_ready.exists():
            assert hosted_cleanup_pending.exited(int(worker_ready.read_text()), None)
    finally:
        handoff.close()
        worker_release.touch()
        if handle is not None and handle.proc.poll() is None:
            release.touch()
            try:
                handle.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                handle.proc.kill()
                handle.proc.wait(timeout=10)
