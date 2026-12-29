"""Tests for agent-ssh's shared reachability probe (probe.py)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_ssh import __main__ as ssh_main
from agent_ssh import _probe_diagnostics, fragment_registry, probe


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


def test_sanitize_probe_error_prefers_proxy_cause_and_redacts_secrets() -> None:
    synthetic_pat = "ghp_" + "1234567890abcdef"
    raw = (
        b"Warning: Permanently added 'host-b' (ED25519) to the list of known hosts.\r\n"
        + (
            "\x1b[31mssh-proxy: tunnel failed for C:\\Users\\alice\\.ssh\\id_ed25519 "
            f"token=supersecret Authorization: Bearer tok123 {synthetic_pat}\x1b[0m\r\n"
        ).encode()
        + b"Connection closed by UNKNOWN port 65535\r\n"
    )
    reason = probe.sanitize_probe_error(raw, returncode=255, timeout=8)
    assert "ssh-proxy: tunnel failed" in reason
    assert "Connection closed by UNKNOWN" not in reason
    assert "alice" not in reason
    assert "~\\.ssh\\id_ed25519" in reason
    assert "supersecret" not in reason
    assert "tok123" not in reason
    assert synthetic_pat not in reason
    assert "\x1b" not in reason
    assert "token=[REDACTED]" in reason
    assert "Authorization: Bearer [REDACTED]" in reason

    quoted_reason = probe.sanitize_probe_error(
        'proxy error token="synthetic \\"quoted\\" secret" '
        "password='synthetic-single' "
        'Authorization: Bearer "synthetic-bearer"',
        returncode=255,
    )
    assert "synthetic" not in quoted_reason
    assert "token=[REDACTED]" in quoted_reason
    assert "password=[REDACTED]" in quoted_reason
    assert "Authorization: Bearer [REDACTED]" in quoted_reason

    assert probe.sanitize_probe_error(b"", timed_out=True, timeout=8) == "timed out after 8s"
    assert (
        probe.sanitize_probe_error(b"proxy starting /home/bob/cfg", timed_out=True, timeout=5)
        == "timed out after 5s (proxy starting ~/cfg)"
    )
    assert probe.sanitize_probe_error(b"", returncode=255) == "ssh exited with code 255"
    long_reason = probe.sanitize_probe_error("x" * 300, returncode=1)
    assert len(long_reason) <= 200
    assert long_reason.endswith("...")


def test_probe_alias_detail_retries_transient_failure_until_reachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def fake_run(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        calls.append(len(calls) + 1)
        if len(calls) < 3:
            return SimpleNamespace(
                returncode=255,
                stderr=(
                    b"ssh-proxy: tunnel unavailable\n"
                    b"Connection closed by UNKNOWN port 65535\n"
                ),
            )
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    result = probe.probe_alias_detail("host-b", 8, retries=2, retry_delay=0.5)
    assert result == probe.ProbeResult(reachable=True, attempts=3, returncode=0)
    assert len(calls) == 3
    assert sleeps == [0.5, 1.0]


@pytest.mark.parametrize(
    "stderr",
    [
        b"Permission denied (publickey).\n",
        b"Host key verification failed.\n",
        b"Bad configuration option: bogus\n",
        b"Bad owner or permissions on /home/alice/.ssh/config\n",
        b"Bad port 'invalid'\n",
    ],
)
def test_probe_alias_detail_stops_immediately_on_permanent_failure(
    monkeypatch: pytest.MonkeyPatch,
    stderr: bytes,
) -> None:
    calls = 0
    sleeps: list[float] = []

    def fake_run(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        return SimpleNamespace(returncode=255, stderr=stderr)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    result = probe.probe_alias_detail("host-b", 8, retries=2, retry_delay=1.0)
    assert result.reachable is False
    assert result.attempts == 1
    assert calls == 1
    assert sleeps == []
    assert result.reason


def test_probe_alias_detail_reports_timeout_after_exhausting_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def fake_run(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        raise subprocess.TimeoutExpired(cmd=["ssh"], timeout=4, stderr=b"proxy warming up")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = probe.probe_alias_detail("host-b", 4, retries=2, retry_delay=0.0)
    assert result.reachable is False
    assert result.timed_out is True
    assert result.attempts == 3
    assert result.reason == "timed out after 4s (proxy warming up)"
    assert calls == 3


@pytest.mark.parametrize(
    ("retries", "retry_delay"),
    [(-1, 0.0), (True, 0.0), (0, -0.1), (0, True)],
)
def test_probe_alias_detail_rejects_invalid_retry_args(
    retries: Any, retry_delay: Any,
) -> None:
    with pytest.raises(ValueError):
        probe.probe_alias_detail("host-a", 8, retries=retries, retry_delay=retry_delay)


def test_probe_aliases_detail_async_retries_and_captures_sanitized_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: dict[str, int] = {"flaky": 0, "down": 0}

    class _FakeProc:
        def __init__(self, rc: int, err: bytes) -> None:
            self.returncode: int | None = None
            self._rc = rc
            self.stderr = asyncio.StreamReader()
            if err:
                self.stderr.feed_data(err)
            self.stderr.feed_eof()

        async def wait(self) -> int:
            self.returncode = self._rc
            return self._rc

        def terminate(self) -> None:
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

    async def fake_exec(*argv: str, **_kwargs: Any) -> _FakeProc:
        alias = argv[-2]
        attempts[alias] += 1
        if alias == "flaky" and attempts[alias] == 2:
            return _FakeProc(0, b"")
        return _FakeProc(
            255,
            b"ssh-proxy: tunnel unavailable\nConnection closed by UNKNOWN port 65535\n",
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    results = probe.probe_aliases_detail(
        ["flaky", "down"], 8, max_workers=2, retries=2, retry_delay=0.0,
    )
    assert results[0] == probe.ProbeResult(reachable=True, attempts=2, returncode=0)
    assert results[1].reachable is False
    assert results[1].attempts == 3
    assert results[1].reason == "ssh-proxy: tunnel unavailable"
    assert attempts == {"flaky": 2, "down": 3}


def test_verify_cli_retries_and_formats_sanitized_diagnostic_with_profile_age(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now_ns = 1_800_000_000_000_000_000
    recent_frag = SimpleNamespace(
        aliases=("down-recent", "flaky"),
        file_identity=SimpleNamespace(modified_ns=now_ns - 15 * 1_000_000_000),
    )
    old_frag = SimpleNamespace(
        aliases=("down-old",),
        file_identity=SimpleNamespace(modified_ns=now_ns - 600 * 1_000_000_000),
    )
    report = SimpleNamespace(
        entries={"recent": recent_frag, "old": old_frag},
        permits_probe=lambda name: name in {"flaky", "down-recent", "down-old"},
    )
    monkeypatch.setattr(
        fragment_registry,
        "FragmentRegistry",
        lambda _config_d: SimpleNamespace(refresh=lambda: report),
    )
    monkeypatch.setattr(time, "time_ns", lambda: now_ns)
    monkeypatch.setattr(time, "sleep", lambda _d: None)

    seen: dict[str, int] = {"flaky": 0, "down-recent": 0, "down-old": 0}

    def fake_run(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        alias = argv[-2]
        seen[alias] += 1
        if alias == "flaky" and seen[alias] >= 2:
            return SimpleNamespace(returncode=0, stderr=b"")
        return SimpleNamespace(
            returncode=255,
            stderr=b"ssh-proxy: tunnel unavailable\nConnection closed by UNKNOWN port 65535\n",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc = ssh_main.main(["verify", "--timeout", "8", "flaky", "down-recent", "down-old"])
    assert rc == 1
    assert seen == {"flaky": 2, "down-recent": 3, "down-old": 3}
    assert capsys.readouterr().out.splitlines() == [
        "[OK]   flaky reachable",
        "[FAIL] down-recent unreachable: ssh-proxy: tunnel unavailable; "
        "after 3 attempts; profile generated 15s ago",
        "[FAIL] down-old unreachable: ssh-proxy: tunnel unavailable; after 3 attempts",
    ]


def test_verify_cli_zero_retries_and_invalid_options(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_registry(monkeypatch, {"host-a"})
    calls = 0

    def fake_run(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            returncode=255,
            stderr=b"ssh: connect to host a: Connection refused",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc = ssh_main.main(["verify", "--retries", "0", "host-a"])
    assert rc == 1
    assert calls == 1
    assert capsys.readouterr().out.splitlines() == [
        "[FAIL] host-a unreachable: ssh: connect to host a: Connection refused",
    ]

    assert ssh_main.main(["verify", "--retries", "-1", "host-a"]) == 2
    assert ssh_main.main(["verify", "--timeout", "0", "host-a"]) == 2


def test_probe_posix_async_succeeds_when_descendant_keeps_stderr_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settled: list[object] = []

    class _HeldStderrProc:
        def __init__(self) -> None:
            self.pid = 424242
            self.returncode: int | None = None
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            self.returncode = 0
            # Simulate BaseSubprocessTransport waiting on an unclosed pipe held
            # by a ProxyCommand descendant after the SSH root already exited 0.
            await asyncio.sleep(60)
            return 0

        def terminate(self) -> None:
            return None

        def kill(self) -> None:
            return None

    async def fake_exec(*_argv: str, **_kwargs: Any) -> _HeldStderrProc:
        return _HeldStderrProc()

    async def fake_settle(
        process: Any,
        _pgid: int | None,
        *,
        leader_anchored: bool = False,
        reader_alive: Any = None,
    ) -> None:
        del leader_anchored, reader_alive
        settled.append(process)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(probe, "_settle_posix_process_group_async", fake_settle)
    monkeypatch.setattr(probe, "_STDERR_DRAIN_GRACE_SECONDS", 0.05)

    started = time.monotonic()
    results = probe.probe_aliases_detail(
        ["host-a"], 5, max_workers=1, retries=2, retry_delay=0.0,
    )
    assert time.monotonic() - started < 2.0
    assert results == [probe.ProbeResult(reachable=True, attempts=1, returncode=0)]
    assert len(settled) == 1


def test_probe_posix_sync_popen_bounds_stderr_tail_and_settles_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    settled: list[tuple[object, int | None]] = []

    class _NoisyPopen:
        def __init__(self, _argv: list[str], **_kwargs: Any) -> None:
            self.pid = 55555
            self.stderr = io.BytesIO(
                b'token="' + b"A" * 10_000 + b'\nCONTINUATION_SECRET"\n'
                b"Connection closed by UNKNOWN port 65535\n"
            )
            self._rc: int | None = 255

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            assert self._rc is not None
            return self._rc

        def poll(self) -> int | None:
            return self._rc

    def fake_settle(
        child: Any,
        owned_pgid: int | None,
        *,
        leader_anchored: bool = True,
        reader_alive: Any = None,
    ) -> int | None:
        del leader_anchored, reader_alive
        settled.append((child, owned_pgid))
        return None

    def fail_if_kernel_waitid_called(_pid: int) -> int | None:
        raise AssertionError("kernel waitid must not run for monkeypatched fake Popen")

    monkeypatch.setattr(subprocess, "Popen", _NoisyPopen)
    monkeypatch.setattr(probe, "_poll_unreaped_exit", fail_if_kernel_waitid_called)
    monkeypatch.setattr(probe, "_settle_posix_process_group_sync", fake_settle)
    result = probe.probe_alias_detail("host-a", 4, retries=0)
    assert result.reachable is False
    assert "CONTINUATION_SECRET" not in result.reason
    assert result.reason == "ssh exited with code 255"
    assert len(settled) == 1

    class _TimeoutPopen:
        def __init__(self, _argv: list[str], **_kwargs: Any) -> None:
            self.pid = 55556
            self.stderr = io.BytesIO(b"ssh-proxy: warming up\n")

        def wait(self, timeout: float | None = None) -> int:
            raise subprocess.TimeoutExpired(cmd=["ssh"], timeout=timeout or 4)

        def poll(self) -> int | None:
            return None

    settled.clear()
    monkeypatch.setattr(subprocess, "Popen", _TimeoutPopen)
    timed = probe.probe_alias_detail("host-a", 4, retries=0)
    assert timed.reachable is False
    assert timed.timed_out is True
    assert timed.reason == "timed out after 4s (ssh-proxy: warming up)"
    assert len(settled) == 1


def test_sanitize_probe_error_prefixed_keys_spaced_home_multiline_and_truncation() -> None:
    prefixed = probe.sanitize_probe_error(
        "proxy: access_token=opaque123 client_secret=private456 "
        "C:\\Users\\Alice Smith\\.ssh\\config C:/Users/Bob Jones/.ssh/key",
        returncode=255,
    )
    assert "opaque123" not in prefixed
    assert "private456" not in prefixed
    assert "access_token=[REDACTED]" in prefixed
    assert "client_secret=[REDACTED]" in prefixed
    assert "Alice" not in prefixed
    assert "Smith" not in prefixed
    assert "Bob" not in prefixed
    assert "Jones" not in prefixed
    assert "~\\.ssh\\config" in prefixed
    assert "~/.ssh/key" in prefixed

    multiline = probe.sanitize_probe_error(
        'proxy: token="first-secret-line\nsecond-secret-line"\n',
        returncode=255,
    )
    assert "first-secret-line" not in multiline
    assert "second-secret-line" not in multiline
    assert "token=[REDACTED]" in multiline

    truncated_only_line = probe.sanitize_probe_error(
        b"LEFTOVER_VALUE_BYTES_AFTER_PREFIX_CUT",
        returncode=255,
        truncated=True,
    )
    assert "LEFTOVER_VALUE" not in truncated_only_line
    assert truncated_only_line == "ssh exited with code 255"

    truncated_with_later_line = probe.sanitize_probe_error(
        b'PARTIAL_PREFIX\nCONTINUATION_SECRET"\nConnection closed by UNKNOWN port 65535\n',
        returncode=255,
        truncated=True,
    )
    assert "CONTINUATION_SECRET" not in truncated_with_later_line
    assert truncated_with_later_line == "ssh exited with code 255"

    json_and_url = probe.sanitize_probe_error(
        '{"error":"tunnel failed","access_token":"JSON_SECRET_123"} '
        "dial https://user:URL_SECRET_123@proxy.example/connect",
        returncode=255,
    )
    assert "JSON_SECRET_123" not in json_and_url
    assert "URL_SECRET_123" not in json_and_url
    assert '"access_token":[REDACTED]' in json_and_url
    assert "https://[REDACTED]@proxy.example/connect" in json_and_url

    negotiate = probe.sanitize_probe_error(
        "proxy failed: Authorization: Negotiate SYNTHETIC_RESPONSE",
        returncode=255,
    )
    assert "SYNTHETIC_RESPONSE" not in negotiate
    assert "Negotiate" not in negotiate
    assert "Authorization: [REDACTED]" in negotiate

    digest = probe.sanitize_probe_error(
        'Proxy-Authorization: Digest username="u", response="SYNTHETIC_DIGEST"',
        returncode=255,
    )
    assert "SYNTHETIC_DIGEST" not in digest
    assert "Proxy-Authorization: [REDACTED]" in digest

    json_auth = probe.sanitize_probe_error(
        '{"Authorization": "Negotiate SYNTHETIC_JSON_AUTH", "error": "denied"}',
        returncode=255,
    )
    assert "SYNTHETIC_JSON_AUTH" not in json_auth
    assert '"error": "denied"' in json_auth

    camel_json = probe.sanitize_probe_error(
        '{"error":"tunnel failed","accessToken":"SYNTHETIC_ACCESS",'
        '"refreshToken":"SYNTHETIC_REFRESH","clientSecret":"SYNTHETIC_CLIENT"}',
        returncode=255,
    )
    assert "SYNTHETIC_ACCESS" not in camel_json
    assert "SYNTHETIC_REFRESH" not in camel_json
    assert "SYNTHETIC_CLIENT" not in camel_json
    assert '"accessToken":[REDACTED]' in camel_json
    assert '"refreshToken":[REDACTED]' in camel_json
    assert '"clientSecret":[REDACTED]' in camel_json


def test_probe_alias_detail_detects_permanent_error_in_earlier_multiline_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    sleeps: list[float] = []

    def fake_run(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            returncode=255,
            stderr=(
                b"Received disconnect from 203.0.113.10 port 22:2: "
                b"Too many authentication failures\n"
                b"Disconnected from 203.0.113.10 port 22\n"
            ),
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    result = probe.probe_alias_detail("host-a", 8, retries=2, retry_delay=1.0)
    assert result.reachable is False
    assert result.retryable is False
    assert result.attempts == 1
    assert calls == 1
    assert sleeps == []
    assert "Too many authentication failures" in result.reason


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PGID and pipe semantics")
def test_posix_pgroup_settlement_anchors_leader_and_skips_unanchored_reused_pgid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.platform == "win32":
        return
    events: list[str] = []

    class _FakeChild:
        def __init__(self, pid: int, rc: int | None) -> None:
            self.pid = pid
            self._rc = rc
            self.returncode = rc

        def poll(self) -> int | None:
            return self._rc

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            events.append("wait")
            self._rc = 0
            self.returncode = 0
            return 0

    def fake_killpg(pgid: int, sig: int) -> None:
        events.append(f"killpg:{pgid}:{sig}")

    monkeypatch.setattr(os, "killpg", fake_killpg)
    monkeypatch.setattr(probe, "_poll_unreaped_exit", lambda _pid: 0)

    anchored_child = _FakeChild(91001, None)
    probe._settle_posix_process_group_sync(
        cast(subprocess.Popen[bytes], anchored_child),
        91001,
        leader_anchored=True,
    )
    assert events == [
        f"killpg:91001:{signal.SIGTERM}",
        f"killpg:91001:{signal.SIGKILL}",
        "wait",
    ]

    events.clear()
    reaped_child = _FakeChild(91002, 0)
    probe._settle_posix_process_group_sync(
        cast(subprocess.Popen[bytes], reaped_child),
        91002,
        leader_anchored=False,
    )
    assert events == []

    events.clear()

    class _AsyncReaped:
        pid = 91003
        returncode = 0

        async def wait(self) -> int:
            return 0

    asyncio.run(
        probe._settle_posix_process_group_async(
            _AsyncReaped(),
            91003,
            leader_anchored=False,
        )
    )
    assert events == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX nonblocking pipe drain test")
def test_sync_stderr_drain_returns_promptly_when_detached_writer_keeps_pipe_open() -> None:
    if sys.platform == "win32":
        return
    r_fd, w_fd = os.pipe()
    reader_file = os.fdopen(r_fd, "rb", buffering=0)
    try:
        os.write(w_fd, b"ssh-proxy: detached child stderr\n")
        capture = _probe_diagnostics.StderrTailCapture()
        stop_event = threading.Event()
        thread = threading.Thread(
            target=probe._drain_sync_stderr_tail,
            args=(reader_file, capture, stop_event),
            daemon=True,
        )
        thread.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and b"detached child stderr" not in capture.data():
            time.sleep(0.02)
        assert b"detached child stderr" in capture.data()
        started = time.monotonic()
        stop_event.set()
        thread.join(timeout=1.0)
        assert not thread.is_alive()
        assert time.monotonic() - started < 1.0
        reader_file.close()
    finally:
        with contextlib.suppress(OSError):
            reader_file.close()
        with contextlib.suppress(OSError):
            os.close(w_fd)


def test_darwin_kqueue_fallback_preserves_ownership_anchor_without_waitid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeKQueue:
        def __init__(self, responses: list[list[object]]) -> None:
            self._responses = responses
            self.closed = False

        def control(
            self,
            _changelist: list[object],
            _max_events: int,
            _timeout: float,
        ) -> list[object]:
            return self._responses.pop(0) if self._responses else []

        def close(self) -> None:
            self.closed = True

    class _FakeChild:
        def __init__(self) -> None:
            self.pid = 92001
            self.returncode: int | None = None

        def poll(self) -> int | None:
            raise AssertionError("poll() must not reap before anchored kqueue settlement")

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            raise AssertionError("wait() must not reap before anchored kqueue settlement")

    import select as select_mod

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(probe, "_ORIG_POPEN", _FakeChild)
    monkeypatch.delattr(os, "waitid", raising=False)
    monkeypatch.setattr(select_mod, "KQ_FILTER_PROC", 1, raising=False)
    monkeypatch.setattr(select_mod, "KQ_NOTE_EXIT", 2, raising=False)
    monkeypatch.setattr(select_mod, "KQ_EV_ADD", 4, raising=False)
    monkeypatch.setattr(select_mod, "KQ_EV_ONESHOT", 8, raising=False)
    monkeypatch.setattr(
        select_mod,
        "kevent",
        lambda pid, **_kw: ("kevent", pid),
        raising=False,
    )

    sync_kq = _FakeKQueue([[("exit-event",)]])
    monkeypatch.setattr(select_mod, "kqueue", lambda: sync_kq, raising=False)
    rc, timed_out, anchored = probe._wait_popen_unreaped_sync(
        cast(subprocess.Popen[bytes], _FakeChild()),
        5,
    )
    assert (rc, timed_out, anchored) == (None, False, True)
    assert sync_kq.closed is True

    async_responses: list[list[object]] = [[], [("exit-event",)]]
    monkeypatch.setattr(
        select_mod,
        "kqueue",
        lambda: _FakeKQueue([async_responses.pop(0)]),
        raising=False,
    )
    monkeypatch.setattr(probe, "_ROOT_EXIT_POLL_SECONDS", 0.01)
    async_rc, async_timed_out, async_anchored = asyncio.run(
        probe._wait_popen_unreaped_async(
            cast(subprocess.Popen[bytes], _FakeChild()),
            5,
        )
    )
    assert (async_rc, async_timed_out, async_anchored) == (None, False, True)


def test_posix_probes_forward_config_file_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_sync: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        seen_sync.append(list(argv))
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = probe.probe_alias_detail("host-a", 5, retries=0, config_file="/etc/ssh/custom.conf")
    assert res.reachable is True
    assert seen_sync[0][:3] == ["ssh", "-F", "/etc/ssh/custom.conf"]

    seen_async: list[tuple[str, ...]] = []

    class _OkProc:
        returncode = 0
        stderr = None

        async def wait(self) -> int:
            return 0

    async def fake_exec(*argv: str, **_kwargs: Any) -> _OkProc:
        seen_async.append(argv)
        return _OkProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    batch = probe.probe_aliases_detail(
        ["host-a"], 5, max_workers=1, retries=0, config_file="/etc/ssh/custom.conf",
    )
    assert batch[0].reachable is True
    assert seen_async[0][:3] == ("ssh", "-F", "/etc/ssh/custom.conf")


def test_auto_reaped_child_loses_anchor_and_never_signals_pgroup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _AutoReapedChild:
        pid = 93001
        returncode: int | None = None

        def poll(self) -> int | None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            raise ChildProcessError("already reaped under ignored SIGCHLD")

    def _raise_child_lost(*_args: Any, **_kwargs: Any) -> Any:
        raise ChildProcessError

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(probe, "_ORIG_POPEN", _AutoReapedChild)
    monkeypatch.setattr(os, "waitid", _raise_child_lost, raising=False)
    monkeypatch.setattr(os, "P_PID", 1, raising=False)
    monkeypatch.setattr(os, "WEXITED", 4, raising=False)
    monkeypatch.setattr(os, "WNOWAIT", 16, raising=False)
    monkeypatch.setattr(os, "WNOHANG", 1, raising=False)

    sync_res = probe._wait_popen_unreaped_sync(
        cast(subprocess.Popen[bytes], _AutoReapedChild()),
        5,
    )
    assert sync_res == (None, False, False)

    async_res = asyncio.run(
        probe._wait_popen_unreaped_async(
            cast(subprocess.Popen[bytes], _AutoReapedChild()),
            5,
        )
    )
    assert async_res == (None, False, False)

    signaled: list[int] = []
    monkeypatch.setattr(os, "killpg", lambda pgid, _sig: signaled.append(pgid), raising=False)
    probe._settle_posix_process_group_sync(
        cast(subprocess.Popen[bytes], _AutoReapedChild()),
        93001,
        leader_anchored=sync_res[2],
    )
    assert signaled == []
