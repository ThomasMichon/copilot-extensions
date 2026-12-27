"""Strictly-typed Windows regressions for headed inner-Copilot survivor waiting."""

from __future__ import annotations

import asyncio
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import zipfile

import pytest

from agent_remote_driver.headed import launcher, survivor_wait
from agent_remote_driver.session_host import bundle


def test_find_live_session_copilot_validates_image_birth_and_safety(
    tmp_path: Path,
) -> None:
    session_id = "11111111-2222-3333-4444-555555555555"
    state_dir = tmp_path / session_id
    state_dir.mkdir()
    (state_dir / "inuse.100.lock").write_text("100", encoding="utf-8")
    (state_dir / "inuse.200.lock").write_text("200", encoding="utf-8")
    (state_dir / "inuse.300.lock").write_text("300", encoding="utf-8")
    (state_dir / "inuse.400.lock").write_text("400", encoding="utf-8")

    outer_birth = 134_400_000_000_000_000
    procs: dict[int, tuple[bool, int | None, str | None]] = {
        # Exited outer wrapper (excluded by exclude_pid)
        100: (True, outer_birth, r"C:\Users\demo\AppData\Local\Microsoft\WinGet\Links\copilot.exe"),
        # Pre-existing older process (rejected by birth floor)
        200: (True, outer_birth - 100_000_000, r"C:\Users\demo\AppData\Local\GitHubCopilotCLI\copilot.exe"),
        # Copilot Desktop app (rejected by image filter)
        300: (True, outer_birth + 5_000_000, r"C:\Program Files (x86)\Microsoft\Copilot\Application\copilot.exe"),
        # Genuine inner Copilot CLI launched after outer shim
        400: (True, outer_birth + 10_000_000, r"C:\Users\demo\AppData\Local\Microsoft\WindowsApps\copilot.exe"),
    }

    found = survivor_wait.find_live_session_copilot(
        session_id,
        exclude_pid=100,
        min_birth_filetime=outer_birth,
        session_state_root=tmp_path,
        inspect_process=lambda pid: procs.get(pid, (False, None, None)),
    )
    assert found == (400, outer_birth + 10_000_000)

    # Path traversal / invalid session IDs fail closed.
    assert survivor_wait.find_live_session_copilot(
        "../escape",
        session_state_root=tmp_path,
        inspect_process=lambda pid: procs.get(pid, (False, None, None)),
    ) is None


@pytest.mark.asyncio
async def test_wait_for_session_survivors_holds_until_chained_inner_copilots_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    session_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    state_dir = tmp_path / session_id
    state_dir.mkdir()
    (state_dir / "inuse.2000.lock").write_text("2000", encoding="utf-8")

    outer_birth = 134_400_000_000_000_000
    polls: dict[int, int] = {2000: 0, 3000: 0}

    def fake_inspect(pid: int) -> tuple[bool, int | None, str | None]:
        if pid == 2000:
            polls[2000] += 1
            if polls[2000] <= 2:
                return True, outer_birth + 5_000_000, r"C:\Users\demo\AppData\Local\GitHubCopilotCLI\copilot.exe"
            # Simulate chained self-update handing off to pid 3000
            (state_dir / "inuse.2000.lock").unlink(missing_ok=True)
            (state_dir / "inuse.3000.lock").write_text("3000", encoding="utf-8")
            return False, None, None
        if pid == 3000:
            polls[3000] += 1
            if polls[3000] <= 2:
                return True, outer_birth + 9_000_000, r"C:\Users\demo\AppData\Local\GitHubCopilotCLI\copilot.exe.old-1"
            (state_dir / "inuse.3000.lock").unlink(missing_ok=True)
            return False, None, None
        return False, None, None

    waited = await survivor_wait.wait_for_session_survivors(
        session_id,
        exited_pid=1000,
        launched_birth=str(outer_birth),
        stop_requested=lambda: False,
        poll_interval=0.005,
        discovery_grace=0.05,
        session_state_root=tmp_path,
        inspect_process=fake_inspect,
        observe_exit_code=lambda pid, _birth: 42 if pid == 3000 else 0,
    )
    assert waited == 42
    assert polls[2000] >= 3
    assert polls[3000] >= 3


@pytest.mark.asyncio
async def test_wait_for_session_survivors_fails_closed_without_birth_or_on_non_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = "11111111-2222-3333-4444-555555555556"
    state_dir = tmp_path / session_id
    state_dir.mkdir()
    (state_dir / "inuse.2000.lock").write_text("2000", encoding="utf-8")

    monkeypatch.setattr(sys, "platform", "win32")
    assert await survivor_wait.wait_for_session_survivors(
        session_id,
        exited_pid=1000,
        launched_birth=None,
        stop_requested=lambda: False,
        poll_interval=0.005,
        session_state_root=tmp_path,
        inspect_process=lambda _pid: (True, 134_400_000_000_000_000, r"C:\bin\copilot.exe"),
    ) is None

    monkeypatch.setattr(sys, "platform", "linux")
    assert await survivor_wait.wait_for_session_survivors(
        session_id,
        exited_pid=1000,
        launched_birth="134400000000000000",
        stop_requested=lambda: False,
        poll_interval=0.005,
        session_state_root=tmp_path,
        inspect_process=lambda _pid: (True, 134_400_000_000_000_000, r"C:\bin\copilot.exe"),
    ) is None


@pytest.mark.asyncio
async def test_pane_child_wait_holds_for_windows_inner_survivor_and_terminate_breaks_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(launcher, "process_start_time", lambda _pid: "134400000000000000")

    release_survivor = asyncio.Event()
    observed: list[tuple[str, int | None, str | None]] = []

    async def fake_wait(
        session_id: str,
        *,
        exited_pid: int | None,
        launched_birth: str | None,
        stop_requested: object,
        **_kwargs: object,
    ) -> int | None:
        observed.append((session_id, exited_pid, launched_birth))
        while not release_survivor.is_set() and not callable(stop_requested):
            await asyncio.sleep(0.01)
        while not release_survivor.is_set():
            if callable(stop_requested) and stop_requested():
                return None
            await asyncio.sleep(0.005)
        return 0

    monkeypatch.setattr(survivor_wait, "wait_for_session_survivors", fake_wait)

    child = launcher._PaneChild(session_id="99999999-8888-7777-6666-555555555555")
    fake_proc = SimpleNamespace(pid=4242, poll=lambda: 0, kill=lambda: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: fake_proc)
    child.launch(["copilot", "--resume", "99999999-8888-7777-6666-555555555555"])

    wait_task = asyncio.create_task(child.wait())
    await asyncio.sleep(0.03)
    assert not wait_task.done()
    assert observed == [("99999999-8888-7777-6666-555555555555", 4242, "134400000000000000")]

    release_survivor.set()
    assert await wait_task == 0

    # Explicit terminate() bypasses survivor waiting cleanly.
    release_survivor.clear()
    child2 = launcher._PaneChild(session_id="99999999-8888-7777-6666-555555555555")
    child2.launch(["copilot", "--resume", "99999999-8888-7777-6666-555555555555"])
    await asyncio.wait_for(child2.terminate(), timeout=1.0)


@pytest.mark.asyncio
async def test_pane_child_uses_child_env_copilot_home_and_reports_alive_for_host_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import cast
    from agent_remote_driver.headed.backend import HeadedBackend
    from agent_remote_driver.session_host.host import ChildProcess, SessionHost

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(launcher, "process_start_time", lambda _pid: "134400000000000000")

    parent_home = tmp_path / "parent-home"
    child_home = tmp_path / "child-home"
    parent_home.mkdir()
    child_home.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(parent_home))

    session_id = "77777777-8888-4999-8aaa-bbbbbbbbbbbb"
    child_session_dir = child_home / "session-state" / session_id
    child_session_dir.mkdir(parents=True)
    (child_session_dir / "inuse.9090.lock").write_text("9090", encoding="utf-8")

    # Verify child env overrides coordinator env for session_state_root.
    seen_roots: list[Path | None] = []
    entered_wait = asyncio.Event()

    async def fake_wait(
        sid: str,
        *,
        exited_pid: int | None,
        launched_birth: str | None,
        stop_requested: object,
        session_state_root: Path | None = None,
        **_kwargs: object,
    ) -> int | None:
        _ = (sid, exited_pid, launched_birth)
        seen_roots.append(session_state_root)
        entered_wait.set()
        while not (callable(stop_requested) and stop_requested()):
            await asyncio.sleep(0.005)
        return None

    monkeypatch.setattr(survivor_wait, "wait_for_session_survivors", fake_wait)

    child = launcher._PaneChild(session_id=session_id)
    fake_proc = SimpleNamespace(pid=4242, poll=lambda: 0, kill=lambda: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: fake_proc)
    child.launch(
        ["copilot", "--resume", session_id],
        env={"COPILOT_HOME": str(child_home)},
    )

    backend = HeadedBackend(child, session_id=session_id, nonce="a" * 64)
    host = SessionHost(cast(ChildProcess, backend), nonce="b" * 64, lifetime_policy="cli")

    wait_task = asyncio.create_task(child.wait())
    await asyncio.wait_for(entered_wait.wait(), timeout=1.0)

    # Finding 1: survivor discovery receives child's COPILOT_HOME/session-state.
    assert seen_roots == [child_home / "session-state"]
    # Finding 2: logical child still reads alive during survivor wait and Host stop releases it.
    assert child.returncode is None
    assert backend.returncode is None
    assert host.child_alive is True

    await asyncio.wait_for(host._terminate_child(), timeout=1.0)
    assert await asyncio.wait_for(wait_task, timeout=1.0) == 0
    assert child.returncode == 0
    assert host.child_alive is False


@pytest.mark.asyncio
async def test_headed_backend_admits_verified_inner_survivor_pid_and_rejects_foreign_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from agent_remote_driver.headed import backend as headed_backend
    from agent_remote_driver.headed.backend import HeadedBackend

    monkeypatch.setattr(
        headed_backend, "admit_daemon_instance",
        lambda *_a, **_kw: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(sys, "platform", "win32")
    outer_birth = 134_400_000_000_000_000
    monkeypatch.setattr(launcher, "process_start_time", lambda _pid: str(outer_birth))

    child_home = tmp_path / "child-home"
    session_id = "66666666-7777-4888-8999-aaaaaaaaaaaa"
    session_dir = child_home / "session-state" / session_id
    session_dir.mkdir(parents=True)
    (session_dir / "inuse.2000.lock").write_text("2000", encoding="utf-8")

    def fake_inspect(pid: int) -> tuple[bool, int | None, str | None]:
        if pid == 2000:
            return True, outer_birth + 5_000_000, r"C:\Users\demo\AppData\Local\Microsoft\WindowsApps\copilot.exe"
        return False, None, None

    monkeypatch.setattr(survivor_wait, "_inspect_windows_process", fake_inspect)

    child = launcher._PaneChild(session_id=session_id)
    fake_proc = SimpleNamespace(pid=1000, poll=lambda: None, kill=lambda: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: fake_proc)
    child.launch(["copilot", "--resume", session_id], env={"COPILOT_HOME": str(child_home)})

    nonce = "c" * 64
    backend = HeadedBackend(child, session_id=session_id, nonce=nonce)
    await backend.serve()
    try:
        port = int(backend.declaration()["port"])

        # Foreign PID 9999 must be rejected fail-closed.
        r1, w1 = await asyncio.open_connection("127.0.0.1", port)
        w1.write((json.dumps({
            "contract": "copilot-driver.headed-sdk", "version": 1,
            "sessionId": session_id, "nonce": nonce,
            "extensionPid": 5555, "nativePid": 9999,
        }) + "\n").encode("utf-8"))
        await w1.drain()
        assert await asyncio.wait_for(r1.read(), timeout=1.0) == b""
        w1.close()
        assert not backend.bound.is_set()
        assert child.pid == 1000

        # Verified inner Copilot CLI survivor PID 2000 must be admitted and update logical PID.
        r2, w2 = await asyncio.open_connection("127.0.0.1", port)
        w2.write((json.dumps({
            "contract": "copilot-driver.headed-sdk", "version": 1,
            "sessionId": session_id, "nonce": nonce,
            "extensionPid": 5556, "nativePid": 2000,
        }) + "\n").encode("utf-8"))
        await w2.drain()
        await asyncio.wait_for(backend.bound.wait(), timeout=1.0)
        assert backend.native_pid == 2000
        assert child.pid == 2000
        w2.close()
        await w2.wait_closed()
        _ = r2
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_survivor_handshake_after_shim_exit_before_wait_poll_and_crash_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from agent_remote_driver.headed import backend as headed_backend
    from agent_remote_driver.headed.backend import HeadedBackend

    monkeypatch.setattr(
        headed_backend, "admit_daemon_instance",
        lambda *_a, **_kw: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(sys, "platform", "win32")
    outer_birth = 134_400_000_000_000_000
    monkeypatch.setattr(launcher, "process_start_time", lambda _pid: str(outer_birth))

    child_home = tmp_path / "child-home"
    session_id = "55555555-6666-4777-8888-999999999999"
    session_dir = child_home / "session-state" / session_id
    session_dir.mkdir(parents=True)
    (session_dir / "inuse.2000.lock").write_text("2000", encoding="utf-8")

    def fake_inspect(pid: int) -> tuple[bool, int | None, str | None]:
        if pid == 2000:
            return True, outer_birth + 5_000_000, r"C:\Users\demo\AppData\Local\Microsoft\WindowsApps\copilot.exe"
        return False, None, None

    monkeypatch.setattr(survivor_wait, "_inspect_windows_process", fake_inspect)

    # Outer shim has ALREADY exited 0 before child.wait() runs!
    child = launcher._PaneChild(session_id=session_id)
    fake_proc = SimpleNamespace(pid=1000, poll=lambda: 0, kill=lambda: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: fake_proc)
    child.launch(["copilot", "--resume", session_id], env={"COPILOT_HOME": str(child_home)})

    nonce = "d" * 64
    backend = HeadedBackend(child, session_id=session_id, nonce=nonce)
    await backend.serve()
    try:
        port = int(backend.declaration()["port"])
        r2, w2 = await asyncio.open_connection("127.0.0.1", port)
        w2.write((json.dumps({
            "contract": "copilot-driver.headed-sdk", "version": 1,
            "sessionId": session_id, "nonce": nonce,
            "extensionPid": 5557, "nativePid": 2000,
        }) + "\n").encode("utf-8"))
        await w2.drain()
        await asyncio.wait_for(backend.bound.wait(), timeout=1.0)
        # Finding 1 (Pass 3): verified survivor marks logical child alive immediately before wait() polls.
        assert child.pid == 2000
        assert child.returncode is None
        w2.close()
        await w2.wait_closed()
        _ = r2
    finally:
        child._terminating = True
        await backend.close()
        if child._survivor_task is not None:
            await asyncio.gather(child._survivor_task, return_exceptions=True)

    # Finding 4 (Pass 3) + Finding 1 (Pass 9): survivor crash exit code (17) is cached
    # across concurrent and repeated wait() callers (e.g. Backend._observe_exit + Host EOF).
    child2 = launcher._PaneChild(session_id=session_id)
    child2.launch(["copilot", "--resume", session_id], env={"COPILOT_HOME": str(child_home)})
    wait_calls = [0]

    async def fake_crash_wait(*_a: object, **_kw: object) -> int | None:
        wait_calls[0] += 1
        return 17

    monkeypatch.setattr(survivor_wait, "wait_for_session_survivors", fake_crash_wait)
    r_a, r_b = await asyncio.gather(child2.wait(), child2.wait())
    assert r_a == 17 and r_b == 17
    assert await child2.wait() == 17
    assert child2.returncode == 17
    assert wait_calls[0] == 1


@pytest.mark.asyncio
async def test_stale_lock_reused_pid_handle_failure_and_terminate_clear_survivor_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from typing import cast
    from agent_remote_driver.headed.backend import HeadedBackend
    from agent_remote_driver.session_host.host import ChildProcess, SessionHost

    monkeypatch.setattr(sys, "platform", "win32")
    session_id = "44444444-5555-4666-8777-888888888888"
    state_dir = tmp_path / session_id
    state_dir.mkdir()
    stale_lock = state_dir / "inuse.7000.lock"
    stale_lock.write_text("7000", encoding="utf-8")
    # Backdate lock mtime to 60s before the reused Copilot PID's creation time.
    old_mtime = 1_700_000_000.0
    os.utime(stale_lock, (old_mtime, old_mtime))
    reused_birth_ft = int((old_mtime + 60.0) * 10_000_000) + survivor_wait._WINDOWS_EPOCH_DIFF_100NS
    outer_birth_ft = reused_birth_ft - 10_000_000

    reused_inspect = lambda pid: (
        (True, reused_birth_ft, r"C:\Users\demo\AppData\Local\GitHubCopilotCLI\copilot.exe")
        if pid == 7000
        else (False, None, None)
    )
    # Finding 1 (Pass 4): stale lock with newer reused Copilot PID must be rejected by both checks.
    assert survivor_wait.find_live_session_copilot(
        session_id, min_birth_filetime=outer_birth_ft, session_state_root=tmp_path,
        inspect_process=reused_inspect,
    ) is None
    assert survivor_wait.verify_session_copilot_pid(
        session_id, 7000, min_birth_filetime=outer_birth_ft, session_state_root=tmp_path,
        inspect_process=reused_inspect,
    ) is None

    # Finding 5 (Pass 4): handle acquisition failure after discovery returns nonzero 1 (never 0).
    fresh_lock = state_dir / "inuse.7001.lock"
    fresh_lock.write_text("7001", encoding="utf-8")
    fresh_mtime = fresh_lock.stat().st_mtime
    fresh_birth_ft = int((fresh_mtime - 1.0) * 10_000_000) + survivor_wait._WINDOWS_EPOCH_DIFF_100NS
    calls = [0]

    def one_shot_inspect(pid: int) -> tuple[bool, int | None, str | None]:
        if pid == 7001:
            calls[0] += 1
            if calls[0] == 1:
                return True, fresh_birth_ft, r"C:\Users\demo\AppData\Local\GitHubCopilotCLI\copilot.exe"
        return False, None, None

    monkeypatch.setattr(survivor_wait, "_inspect_windows_process", one_shot_inspect)
    monkeypatch.setattr(survivor_wait, "_open_verified_windows_handle", lambda _p, _b: None)
    rc = await survivor_wait.wait_for_session_survivors(
        session_id,
        exited_pid=1000,
        launched_birth=str(fresh_birth_ft - 5_000_000),
        stop_requested=lambda: False,
        poll_interval=0.005,
        discovery_grace=0.02,
        session_state_root=tmp_path,
    )
    assert rc == 1

    # Finding 4 (Pass 4): explicit terminate() after survivor admission clears _survivor_alive.
    monkeypatch.setattr(launcher, "process_start_time", lambda _pid: str(fresh_birth_ft - 5_000_000))
    child = launcher._PaneChild(session_id=session_id)
    killed = [False]
    fake_proc = SimpleNamespace(
        pid=1000,
        poll=lambda: -9 if killed[0] else None,
        kill=lambda: killed.__setitem__(0, True),
    )
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: fake_proc)
    child.launch(["copilot", "--resume", session_id])
    child._record_survivor(7001, fresh_birth_ft)
    assert child.returncode is None

    backend = HeadedBackend(child, session_id=session_id, nonce="e" * 64)
    host = SessionHost(cast(ChildProcess, backend), nonce="f" * 64, lifetime_policy="cli")
    assert host.child_alive is True
    await asyncio.wait_for(host._terminate_child(), timeout=1.0)
    assert child.returncode == -9
    assert host.child_alive is False

    # Finding 1 (Pass 16): even BEFORE wait() starts survivor discovery, an exited outer shim
    # does not expose a non-None returncode on Windows, so explicit Host stop is never ignored.
    child_pre = launcher._PaneChild(session_id=session_id)
    pre_proc = SimpleNamespace(pid=1001, poll=lambda: 0, kill=lambda: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: pre_proc)
    child_pre.launch(["copilot", "--resume", session_id])
    assert child_pre.returncode is None
    backend_pre = HeadedBackend(child_pre, session_id=session_id, nonce="a" * 64)
    host_pre = SessionHost(cast(ChildProcess, backend_pre), nonce="b" * 64, lifetime_policy="cli")
    assert host_pre.child_alive is True
    await asyncio.wait_for(host_pre._terminate_child(), timeout=1.0)
    assert child_pre.returncode == 0
    assert host_pre.child_alive is False


@pytest.mark.asyncio
async def test_wait_for_session_survivors_handles_delayed_initial_and_successor_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    session_id = "33333333-4444-4555-8666-777777777777"
    state_dir = tmp_path / session_id
    state_dir.mkdir()
    outer_birth = 134_400_000_000_000_000

    # Initially NO lock exists; inner pid 2100 publishes its lock after 25ms, exits,
    # then successor pid 2200 publishes its lock 25ms later (testing both delayed initial
    # and delayed self-update successor lock publication).
    live: dict[int, tuple[int, str]] = {}

    async def schedule_locks() -> None:
        await asyncio.sleep(0.025)
        (state_dir / "inuse.2100.lock").write_text("2100", encoding="utf-8")
        live[2100] = (outer_birth + 5_000_000, r"C:\Users\demo\AppData\Local\GitHubCopilotCLI\copilot.exe")
        await asyncio.sleep(0.025)
        live.pop(2100, None)
        (state_dir / "inuse.2100.lock").unlink(missing_ok=True)
        await asyncio.sleep(0.025)
        (state_dir / "inuse.2200.lock").write_text("2200", encoding="utf-8")
        live[2200] = (outer_birth + 9_000_000, r"C:\Users\demo\AppData\Local\GitHubCopilotCLI\copilot.exe")
        await asyncio.sleep(0.025)
        live.pop(2200, None)
        (state_dir / "inuse.2200.lock").unlink(missing_ok=True)

    seen_pids: list[int] = []
    driver = asyncio.create_task(schedule_locks())
    try:
        rc = await survivor_wait.wait_for_session_survivors(
            session_id,
            exited_pid=1000,
            launched_birth=str(outer_birth),
            stop_requested=lambda: False,
            poll_interval=0.005,
            discovery_grace=0.15,
            session_state_root=tmp_path,
            inspect_process=lambda pid: (True, live[pid][0], live[pid][1]) if pid in live else (False, None, None),
            on_survivor=lambda pid, _b: seen_pids.append(pid),
            observe_exit_code=lambda pid, _b: 0 if pid == 2100 else 19,
        )
    finally:
        await driver
    assert seen_pids == [2100, 2200]
    assert rc == 19

    # Stop request interrupts discovery_grace promptly.
    stop_flag = [False]

    async def stop_soon() -> None:
        await asyncio.sleep(0.02)
        stop_flag[0] = True

    stopper = asyncio.create_task(stop_soon())
    try:
        stopped_rc = await asyncio.wait_for(
            survivor_wait.wait_for_session_survivors(
                session_id,
                exited_pid=1000,
                launched_birth=str(outer_birth),
                stop_requested=lambda: stop_flag[0],
                poll_interval=0.005,
                discovery_grace=10.0,
                session_state_root=tmp_path,
                inspect_process=lambda _pid: (False, None, None),
            ),
            timeout=1.0,
        )
    finally:
        await stopper
    assert stopped_rc is None


def test_session_host_bundle_includes_survivor_wait_module(tmp_path: Path) -> None:
    archive, _digest = bundle.build_session_host_bundle(tmp_path)
    with zipfile.ZipFile(archive) as zf:
        assert "agent_remote_driver/headed/survivor_wait.py" in zf.namelist()
