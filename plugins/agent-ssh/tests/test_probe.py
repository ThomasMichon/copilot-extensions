"""Tests for agent-ssh's shared reachability probe (probe.py)."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_ssh import __main__ as ssh_main
from agent_ssh import fragment_registry, probe


@pytest.fixture(autouse=True)
def posix_probe_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "IS_WINDOWS", False)


def test_probe_alias_reachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0)
    )
    assert probe.probe_alias("host-a", 8) is True


def test_probe_alias_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=255)
    )
    assert probe.probe_alias("host-a", 8) is False


def test_probe_alias_uses_shell_agnostic_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, list[str]] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        captured["argv"] = argv
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    probe.probe_alias("host-a", 5)
    assert captured["argv"][-2:] == ["host-a", "exit 0"]
    assert "ConnectTimeout=5" in captured["argv"]


class _FakeReport:
    def __init__(self, allowed: set[str]) -> None:
        self._allowed = allowed

    def permits_probe(self, name: str) -> bool:
        return name in self._allowed


def _patch_registry(monkeypatch: pytest.MonkeyPatch, allowed: set[str]) -> None:
    report = _FakeReport(allowed)
    monkeypatch.setattr(
        fragment_registry,
        "FragmentRegistry",
        lambda _config_d: SimpleNamespace(refresh=lambda: report),
    )


def test_verify_probes_permitted_hosts_in_parallel_and_preserves_order(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    names = ["host-a", "host-b", "host-c", "host-d"]
    _patch_registry(monkeypatch, set(names))
    barrier = threading.Barrier(len(names), timeout=3.0)
    delays = {"host-a": 0.06, "host-b": 0.04, "host-c": 0.02, "host-d": 0.0}

    def fake_probe(name: str, timeout: int) -> bool:
        assert timeout == 7
        barrier.wait()
        time.sleep(delays[name])
        return True

    monkeypatch.setattr(ssh_main, "probe_alias", fake_probe)
    rc = ssh_main.main(["verify", "--timeout", "7", *names])
    assert rc == 0
    assert capsys.readouterr().out.splitlines() == [
        "[OK]   host-a reachable",
        "[OK]   host-b reachable",
        "[OK]   host-c reachable",
        "[OK]   host-d reachable",
    ]


def test_verify_mixed_permitted_unpermitted_and_unreachable_preserves_order_and_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_registry(monkeypatch, {"ok-1", "fail-1", "ok-2"})
    probed: list[str] = []
    lock = threading.Lock()

    def fake_probe(name: str, timeout: int) -> bool:
        with lock:
            probed.append(name)
        if name == "ok-1":
            time.sleep(0.03)
        return name != "fail-1"

    monkeypatch.setattr(ssh_main, "probe_alias", fake_probe)
    rc = ssh_main.main(["verify", "ok-1", "blocked-a", "fail-1", "ok-2", "blocked-b", "ok-1"])
    assert rc == 1
    assert sorted(probed) == ["fail-1", "ok-1", "ok-1", "ok-2"]
    assert capsys.readouterr().out.splitlines() == [
        "[OK]   ok-1 reachable",
        "[FAIL] blocked-a is not permitted by current managed-profile evidence; "
        "run `agent-ssh doctor`",
        "[FAIL] fail-1 unreachable",
        "[OK]   ok-2 reachable",
        "[FAIL] blocked-b is not permitted by current managed-profile evidence; "
        "run `agent-ssh doctor`",
        "[OK]   ok-1 reachable",
    ]


def test_verify_all_unpermitted_skips_probes_and_returns_one(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_registry(monkeypatch, set())

    def must_not_probe(*_args: object, **_kwargs: object) -> bool:
        raise AssertionError("probe_alias must not run for unpermitted hosts")

    monkeypatch.setattr(ssh_main, "probe_alias", must_not_probe)
    rc = ssh_main.main(["verify", "denied-a", "denied-b"])
    assert rc == 1
    assert capsys.readouterr().out.splitlines() == [
        "[FAIL] denied-a is not permitted by current managed-profile evidence; "
        "run `agent-ssh doctor`",
        "[FAIL] denied-b is not permitted by current managed-profile evidence; "
        "run `agent-ssh doctor`",
    ]


def test_verify_bounds_concurrency_to_max_workers(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cap = 3
    names = [f"host-{idx}" for idx in range(9)]
    _patch_registry(monkeypatch, set(names))
    monkeypatch.setattr(ssh_main, "_VERIFY_MAX_WORKERS", cap)
    lock = threading.Lock()
    active = 0
    peak = 0

    def fake_probe(_name: str, _timeout: int) -> bool:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.02)
            return True
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(ssh_main, "probe_alias", fake_probe)
    rc = ssh_main.main(["verify", *names])
    assert rc == 0
    assert 1 < peak <= cap
    assert capsys.readouterr().out.splitlines() == [
        f"[OK]   {name} reachable" for name in names
    ]


def test_probe_many_windows_cancellation_cleans_up_active_and_skips_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling multi-host probes delivers one cancellation per active task
    and lets slower siblings complete awaited cleanup without recancellation."""
    started: list[str] = []
    cleaned_up: list[str] = []
    cleanup_interrupted: list[str] = []
    both_started = asyncio.Event()
    cleanup_delays = {"win-a": 0.01, "win-b": 0.08}

    async def fake_probe_windows(
        name: str, _timeout: int, *, config_file: str | None = None,
    ) -> bool:
        del config_file
        started.append(name)
        if len(started) == 2:
            both_started.set()
        try:
            await asyncio.sleep(60)
            return True
        finally:
            try:
                await asyncio.sleep(cleanup_delays[name])
                cleaned_up.append(name)
            except asyncio.CancelledError:
                cleanup_interrupted.append(name)
                raise

    monkeypatch.setattr(probe, "_probe_windows", fake_probe_windows)

    async def _exercise() -> None:
        task = asyncio.create_task(
            probe._probe_many_windows(
                ["win-a", "win-b", "win-c", "win-d"], 8, max_workers=2,
            )
        )
        await asyncio.wait_for(both_started.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_exercise())
    assert started == ["win-a", "win-b"]
    assert cleanup_interrupted == []
    assert sorted(cleaned_up) == ["win-a", "win-b"]


@pytest.mark.parametrize("is_windows", [True, False])
def test_verify_unpatched_multi_host_uses_cancellable_event_loop(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    is_windows: bool,
) -> None:
    _patch_registry(monkeypatch, {"host-a", "host-b"})
    monkeypatch.setattr(probe, "IS_WINDOWS", is_windows)
    seen: dict[str, Any] = {}

    def fake_batch(
        names: list[str], timeout: int, *, max_workers: int,
    ) -> list[bool]:
        seen["names"] = list(names)
        seen["timeout"] = timeout
        seen["max_workers"] = max_workers
        return [True, False]

    monkeypatch.setattr(probe, "probe_aliases", fake_batch)
    rc = ssh_main.main(["verify", "--timeout", "6", "host-a", "blocked", "host-b"])
    assert rc == 1
    assert seen == {"names": ["host-a", "host-b"], "timeout": 6, "max_workers": 2}
    assert capsys.readouterr().out.splitlines() == [
        "[OK]   host-a reachable",
        "[FAIL] blocked is not permitted by current managed-profile evidence; "
        "run `agent-ssh doctor`",
        "[FAIL] host-b unreachable",
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGINT child-termination check")
def test_verify_cli_process_sigint_terminates_active_probes_and_exits_promptly(
    tmp_path: Path,
) -> None:
    """Sending SIGINT directly to the POSIX ``agent-ssh verify`` PID terminates
    active child SSH processes, skips queued hosts, and exits promptly."""
    if sys.platform == "win32":
        return
    config_d = tmp_path / "config.d"
    config_d.mkdir()
    pid_dir = tmp_path / "pids"
    pid_dir.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_ssh = fake_bin / "ssh"
    fake_ssh.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$$" > "{pid_dir}/$$.pid"\n'
        "exec sleep 60\n",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "agent_ssh",
            "verify",
            "--config-d",
            str(config_d),
            "--timeout",
            "30",
            "host-a",
            "host-b",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    pgid = os.getpgid(proc.pid)
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(list(pid_dir.glob("*.pid"))) < 2:
            time.sleep(0.05)
        pids = [int(p.read_text(encoding="utf-8").strip()) for p in pid_dir.glob("*.pid")]
        assert len(pids) == 2
        started_interrupt = time.monotonic()
        os.kill(proc.pid, signal.SIGINT)
        proc.wait(timeout=5.0)
        assert time.monotonic() - started_interrupt < 5.0
        for child_pid in pids:
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)
    finally:
        if proc.poll() is None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=5.0)
        for pid_file in pid_dir.glob("*.pid"):
            try:
                child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                if os.getpgid(child_pid) == pgid:
                    os.kill(child_pid, signal.SIGKILL)
            except (OSError, ValueError):
                pass


def test_probe_many_async_cancels_blocked_sibling_on_first_exception() -> None:
    """When one probe raises, ``_probe_many_async`` cancels and joins blocked
    siblings immediately instead of waiting for them to finish."""
    sibling_started = asyncio.Event()
    sibling_cleaned = False

    async def probe_coro(name: str, _timeout: int) -> bool:
        nonlocal sibling_cleaned
        if name == "blocked":
            sibling_started.set()
            try:
                await asyncio.sleep(60)
                return True
            finally:
                sibling_cleaned = True
        await asyncio.wait_for(sibling_started.wait(), timeout=2.0)
        raise RuntimeError("probe boom")

    started = time.monotonic()
    with pytest.raises(RuntimeError, match="probe boom"):
        asyncio.run(
            probe._probe_many_async(
                ["blocked", "failing"], 8, max_workers=2, probe_coro=probe_coro,
            )
        )
    assert time.monotonic() - started < 2.0
    assert sibling_cleaned is True


def test_verify_keyboard_interrupt_cancels_queued_probes_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = ["h0", "h1", "h2", "h3", "h4", "h5"]
    _patch_registry(monkeypatch, set(names))
    monkeypatch.setattr(ssh_main, "_VERIFY_MAX_WORKERS", 2)
    started: list[str] = []
    lock = threading.Lock()
    release = threading.Event()
    two_running = threading.Event()

    def fake_probe(name: str, _timeout: int) -> bool:
        with lock:
            started.append(name)
            if len(started) >= 2:
                two_running.set()
        release.wait(timeout=2.0)
        return True

    monkeypatch.setattr(ssh_main, "probe_alias", fake_probe)

    orig_result = Future.result

    def interrupt_on_wait(self: Future[Any], timeout: float | None = None) -> Any:
        del timeout
        assert two_running.wait(timeout=2.0)
        raise KeyboardInterrupt

    monkeypatch.setattr(Future, "result", interrupt_on_wait)
    try:
        with pytest.raises(KeyboardInterrupt):
            ssh_main.main(["verify", *names])
    finally:
        monkeypatch.setattr(Future, "result", orig_result)
        release.set()

    time.sleep(0.05)
    assert len(started) == 2
    assert set(started) == {"h0", "h1"}
