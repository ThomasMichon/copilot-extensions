"""On-demand control authority: configured-vs-available, backoff, recovery."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import os
import shlex
import subprocess
import sys
import threading
import time
from typing import Any, cast

from fastapi.testclient import TestClient
import pytest

from agent_dispatch import config
from agent_dispatch.control_authority import ControlAuthority, as_control_authority
from agent_dispatch.coordinator import create_app
from agent_dispatch.queue import TaskQueue
from agent_dispatch.registrar_discovery import RegistrarSources
from tests._helpers import TEST_REPO


class FakeFetch:
    def __init__(self, value: str | None = None, *, delay: float = 0.0) -> None:
        self.value = value
        self.delay = delay
        self.calls = 0
        self._lock = threading.Lock()

    def __call__(self, command: str) -> tuple[str | None, str | None]:
        with self._lock:
            self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        return (self.value, None) if self.value is not None else (None, "exited 1")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _authority(fetch: FakeFetch, clock: Clock | None = None) -> ControlAuthority:
    return ControlAuthority(command="vault get control", fetch=fetch, clock=clock or Clock())


def test_configured_never_fetches_and_unconfigured_is_inert() -> None:
    fetch = FakeFetch()
    authority = _authority(fetch)
    assert authority.configured
    assert fetch.calls == 0
    assert not as_control_authority(None).configured
    assert as_control_authority(None).current() is None
    assert as_control_authority("direct").current() == "direct"
    assert "direct" not in repr(as_control_authority("direct"))


def _settled(authority: ControlAuthority) -> str | None:
    """Trigger a due background fetch, wait for it, then read the cache."""
    first = authority.current()
    assert authority.wait_for_fetch(5.0)
    return first if first is not None else authority.peek()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows service command and PowerShell")
def test_windows_vault_service_command_follows_stable_launcher_across_slot_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch.install_paths import coordinator_service_environment

    monkeypatch.setenv("PSExecutionPolicyPreference", "Restricted")
    example = (
        Path(__file__).resolve().parents[1]
        / "docs" / "examples" / "windows-vault-control.env.example"
    )
    (tmp_path / "service.env").write_bytes(example.read_bytes())
    home = tmp_path / "profile with spaces"
    stable = home / ".local" / "bin"
    stable.mkdir(parents=True)
    (stable / "agent-vault.ps1").write_text(
        """\
if (($args -join '|') -cne 'get|Example/Dispatch Control|password|--require-running') { exit 3 }
$selection = (Get-Content -LiteralPath (Join-Path $PSScriptRoot 'current-version') -Raw).Trim()
$slot = Join-Path $PSScriptRoot ('versions/' + $selection + '/response')
[Console]::WriteLine((Get-Content -LiteralPath $slot -Raw).Trim())
""",
        encoding="ascii",
    )
    current = stable / "current-version"
    old = stable / "versions" / "old" / "response"
    new = stable / "versions" / "new" / "response"
    for path in (old, new):
        path.parent.mkdir(parents=True)
    old.write_text("fixture-first", encoding="ascii")
    new.write_text("fixture-second", encoding="ascii")
    env = {"SYSTEMROOT": os.environ["SystemRoot"], "USERPROFILE": str(home)}
    settings = coordinator_service_environment(env, tmp_path, strict=True)
    command = settings["AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"]

    def resolve(expected: str) -> None:
        authority = ControlAuthority(command=command)
        try:
            assert _settled(authority) == expected
        finally:
            authority.close()

    current.write_text("old", encoding="ascii")
    resolve("fixture-first")
    current.write_text("new", encoding="ascii")
    old.unlink()
    resolve("fixture-second")


def test_failure_is_not_cached_backoff_doubles_and_recovery_caches(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = Clock()
    fetch = FakeFetch()
    authority = _authority(fetch, clock)
    assert _settled(authority) is None
    assert fetch.calls == 1
    clock.now += 4.9
    assert _settled(authority) is None  # inside the 5s backoff: no fetch
    assert fetch.calls == 1
    clock.now += 0.2
    assert _settled(authority) is None
    assert fetch.calls == 2
    clock.now += 9.9
    assert _settled(authority) is None  # backoff doubled to 10s
    assert fetch.calls == 2
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "exited 1" in warnings[0].getMessage()

    fetch.value = "secret-control"
    clock.now += 0.2
    assert authority.current() is None  # the fetch never runs on the caller
    assert authority.wait_for_fetch(5.0)
    assert fetch.calls == 3
    assert authority.current() == "secret-control"
    assert fetch.calls == 3  # success is cached
    assert all("secret-control" not in r.getMessage() for r in caplog.records)


def test_backoff_is_bounded() -> None:
    clock = Clock()
    fetch = FakeFetch()
    authority = ControlAuthority(
        command="c", fetch=fetch, clock=clock, initial_backoff=5, max_backoff=12,
    )
    for _ in range(4):
        clock.now += 100
        _settled(authority)
    calls = fetch.calls
    clock.now += 12.1
    _settled(authority)
    assert fetch.calls == calls + 1


def _wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_no_caller_ever_waits_on_a_fetch_and_fetch_is_single_flight() -> None:
    fetch = FakeFetch("control", delay=1.0)
    authority = _authority(fetch)
    results: list[str | None] = []
    elapsed: list[float] = []

    def call() -> None:
        started = time.monotonic()
        results.append(authority.current())
        elapsed.append(time.monotonic() - started)

    callers = [threading.Thread(target=call) for _ in range(8)]
    for thread in callers:
        thread.start()
    for thread in callers:
        thread.join()
    # Every caller -- including the one that triggered the fetch -- is told
    # "unavailable" at once; the fetch runs once, on a daemon thread.
    assert results == [None] * 8
    assert max(elapsed) < 0.5
    fetcher = authority._fetcher
    assert fetcher is not None and fetcher.daemon
    assert authority.wait_for_fetch(5.0)
    assert fetch.calls == 1
    assert authority.current() == "control"
    assert fetch.calls == 1


def test_current_respects_backoff_without_starting_a_fetch() -> None:
    clock = Clock()
    fetch = FakeFetch()
    authority = _authority(fetch, clock)
    assert _settled(authority) is None
    assert authority.current() is None
    assert authority.wait_for_fetch(5.0)
    assert fetch.calls == 1
    fetch.value = "control"
    clock.now += 5
    assert authority.current() is None
    assert _wait_for(lambda: authority.peek() == "control")


def test_resolved_value_equal_to_data_token_is_rejected() -> None:
    fetch = FakeFetch("data")
    authority = _authority(fetch)
    authority.reject_value("data")
    assert _settled(authority) is None
    assert fetch.calls == 1


def test_run_token_command_detailed_reports_reason_without_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcomes: list[subprocess.CompletedProcess[str] | BaseException] = [
        subprocess.CompletedProcess(["vault"], 1, stdout="secret-ish", stderr=""),
        subprocess.CompletedProcess(["vault"], 0, stdout="tok\n", stderr=""),
        subprocess.CompletedProcess(["vault"], 0, stdout="  ", stderr=""),
        subprocess.TimeoutExpired(["vault"], 30),
        FileNotFoundError("vault"),
    ]

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv == ["vault", "get", "control"]
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(subprocess, "run", fake_run)
    command = "vault get control"
    assert config.run_token_command_detailed(command) == (None, "exited 1")
    assert config.run_token_command_detailed(command) == ("tok", None)
    assert config.run_token_command_detailed(command) == (None, "produced no output")
    assert config.run_token_command_detailed(command) == (None, "timed out")
    assert config.run_token_command_detailed(command) == (
        None, "could not run (FileNotFoundError)",
    )


@pytest.fixture
def pool_app(tmp_path: Path) -> Any:
    clock = Clock()
    fetch = FakeFetch()
    authority = _authority(fetch, clock)
    sources = RegistrarSources(
        base=tmp_path / "registrar", dropins=tmp_path / "absent.d",
        activation_source=cast(Any, lambda: None),
    )
    app = create_app(
        TaskQueue(str(tmp_path / "queue.db")), token="data", control_token=authority,
        cohort_sources=sources, wake_is_active=lambda: True,
        pool_publication_enabled=True, sweep_interval=1, enable_mcp=False,
    )
    return app, fetch, clock, authority


def test_pool_publication_starts_while_vault_is_unavailable_then_recovers(
    pool_app: Any,
) -> None:
    app, fetch, clock, authority = pool_app
    with TestClient(app) as api:
        assert api.get("/health", headers={"Authorization": "Bearer data"}).status_code == 200
        assert fetch.calls == 0  # startup never fetches
        # Data-bearer routes keep working while control is unavailable.
        assert api.get("/tasks", headers={"Authorization": "Bearer data"}).status_code == 200

        unavailable = api.get("/pool-catalog", headers={"Authorization": "Bearer control"})
        assert unavailable.status_code == 503
        assert "temporarily unavailable" in unavailable.text
        assert authority.wait_for_fetch(5.0)
        assert fetch.calls == 1

        fetch.value = "control"
        clock.now += 60
        assert api.get(
            "/pool-catalog", headers={"Authorization": "Bearer control"},
        ).status_code == 503  # kicks off the background fetch
        assert authority.wait_for_fetch(5.0)
        recovered = api.get("/pool-catalog", headers={"Authorization": "Bearer control"})
        assert recovered.status_code == 200, recovered.text
        wrong = api.get("/pool-catalog", headers={"Authorization": "Bearer nope"})
        assert wrong.status_code == 401


def test_control_route_reports_retryable_unavailability_without_data_token(
    tmp_path: Path,
) -> None:
    fetch = FakeFetch()
    clock = Clock()
    authority = _authority(fetch, clock)
    app = create_app(
        TaskQueue(str(tmp_path / "q.db")), control_token=authority, enable_mcp=False,
    )
    with TestClient(app) as api:
        response = api.get("/pool-catalog", headers={"Authorization": "Bearer control"})
        assert response.status_code == 503
        detail = response.json()["detail"]
        assert detail["reason"] == "control_authority_temporarily_unavailable"
        assert detail["retryable"] is True
        assert authority.wait_for_fetch(5.0)
        fetch.value = "control"
        clock.now += 60
        assert api.get(
            "/pool-catalog", headers={"Authorization": "Bearer control"},
        ).status_code == 503
        assert authority.wait_for_fetch(5.0)
        response = api.get("/pool-catalog", headers={"Authorization": "Bearer control"})
        assert response.status_code == 200, response.text


def test_unconfigured_control_authority_keeps_not_configured_semantics(tmp_path: Path) -> None:
    app = create_app(TaskQueue(str(tmp_path / "q.db")), enable_mcp=False)
    with TestClient(app) as api:
        response = api.get("/pool-catalog", headers={"Authorization": "Bearer x"})
    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == "control_authority_not_configured"
    assert response.json()["detail"]["retryable"] is False


def test_start_does_not_wait_for_a_slow_control_fetch(tmp_path: Path) -> None:
    fetch = FakeFetch("control", delay=2.0)
    authority = _authority(fetch)
    queue = TaskQueue(str(tmp_path / "q.db"))
    app = create_app(queue, token="data", control_token=authority, enable_mcp=False)
    headers = {"Authorization": "Bearer data"}
    with TestClient(app) as api:
        task_id = cast(Any, queue.create("work", repo=TEST_REPO)).id
        claimed = api.post("/claim", json={"worker_id": "w1", "repo": TEST_REPO}, headers=headers)
        assert claimed.status_code == 200, claimed.text
        started_at = time.monotonic()
        started = api.post(
            f"/tasks/{task_id}/start",
            json={"worker_id": "w1", "owner_session_id": "s1"}, headers=headers,
        )
        # Ownership committed and answered well inside the client budget,
        # tokenless, while the fetch continues in the background.
        assert started.status_code == 200, started.text
        assert time.monotonic() - started_at < 1.0
        assert "task_token" not in started.json()
        assert started.json()["status"] == "started"
        assert _wait_for(lambda: authority.peek() == "control")
        assert fetch.calls == 1


def test_slow_fetch_never_holds_a_control_request(tmp_path: Path) -> None:
    fetch = FakeFetch("control", delay=2.0)
    authority = _authority(fetch)
    queue = TaskQueue(str(tmp_path / "q.db"))
    app = create_app(queue, token="data", control_token=authority, enable_mcp=False)
    control = {"Authorization": "Bearer control"}
    with TestClient(app) as api:
        for path in ("/pool-catalog", "/tasks"):
            started_at = time.monotonic()
            response = api.get(path, headers=control)
            # Answered as retryable 503 well inside DispatchClient's 10s
            # budget instead of waiting out the 2s fetch.
            assert time.monotonic() - started_at < 1.0
            assert response.status_code == 503, response.text
            assert "temporarily unavailable" in response.text
        assert fetch.calls == 1  # single-flight across both requests
        assert _wait_for(lambda: authority.peek() == "control")
        assert api.get("/pool-catalog", headers=control).status_code == 200
        assert api.get("/tasks", headers=control).status_code == 200
        assert fetch.calls == 1


_SLOW_COMMAND = shlex.join([sys.executable, "-c", "import time; time.sleep(60)"])


def _wait_for_child(authority: ControlAuthority) -> subprocess.Popen[str]:
    assert _wait_for(lambda: authority._child is not None, timeout=10.0)
    child = authority._child
    assert child is not None and child.poll() is None
    return child


def test_close_reaps_an_in_flight_fetch_and_stops_fetching() -> None:
    authority = ControlAuthority(command=_SLOW_COMMAND)
    assert authority.current() is None
    child = _wait_for_child(authority)
    started = time.monotonic()
    authority.close()
    assert time.monotonic() - started < 5.0
    assert child.poll() is not None  # terminated and reaped, not abandoned
    assert authority.wait_for_fetch(0)
    fetcher = authority._fetcher
    assert authority.current() is None
    assert authority._fetcher is fetcher and authority._child is None  # no new fetch


def test_app_shutdown_reaps_an_in_flight_fetch(tmp_path: Path) -> None:
    authority = ControlAuthority(command=_SLOW_COMMAND)
    app = create_app(
        TaskQueue(str(tmp_path / "q.db")), control_token=authority, enable_mcp=False,
    )
    with TestClient(app) as api:
        response = api.get("/pool-catalog", headers={"Authorization": "Bearer control"})
        assert response.status_code == 503
        child = _wait_for_child(authority)
    assert child.poll() is not None
    assert authority.wait_for_fetch(0)


def test_owned_fetch_resolves_a_real_command() -> None:
    command = shlex.join([sys.executable, "-c", "print('owned-token')"])
    authority = ControlAuthority(command=command)
    assert _settled(authority) == "owned-token"
    assert authority._child is None


def _descendant_command(pid_file: Path, *, wrapper_waits: bool) -> str:
    """A wrapper that spawns a sleeping grandchild inheriting its stdout."""
    script = (
        "import subprocess, sys, time\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(g.pid))\n"
        + ("time.sleep(60)\n" if wrapper_waits else "")
    )
    return shlex.join([sys.executable, "-c", script])


def _pid_gone(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return True
    return stat.rsplit(")", 1)[1].split()[0] == "Z"  # reaped later by init


def _grandchild_pid(pid_file: Path) -> int:
    assert _wait_for(lambda: pid_file.exists() and pid_file.read_text() != "", timeout=10.0)
    pid = int(pid_file.read_text())
    assert not _pid_gone(pid)
    return pid


posix_proc_only = pytest.mark.skipif(
    not Path("/proc/self/stat").exists(), reason="needs POSIX process groups and /proc",
)


@posix_proc_only
def test_close_settles_a_pipe_inheriting_descendant(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    authority = ControlAuthority(command=_descendant_command(pid_file, wrapper_waits=True))
    assert authority.current() is None
    _wait_for_child(authority)
    grandchild = _grandchild_pid(pid_file)
    started = time.monotonic()
    authority.close()
    assert time.monotonic() - started < 8.0
    assert authority.wait_for_fetch(0)
    assert _wait_for(lambda: _pid_gone(grandchild), timeout=5.0)


@posix_proc_only
def test_fetch_timeout_settles_a_pipe_inheriting_descendant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import control_authority

    monkeypatch.setattr(control_authority, "FETCH_TIMEOUT", 1.0)
    pid_file = tmp_path / "grandchild.pid"
    # The wrapper exits at once; only the grandchild keeps stdout open, which
    # an unbounded communicate() would wait on forever.
    authority = ControlAuthority(command=_descendant_command(pid_file, wrapper_waits=False))
    started = time.monotonic()
    assert authority.current() is None
    grandchild = _grandchild_pid(pid_file)
    assert authority.wait_for_fetch(10.0)
    assert time.monotonic() - started < 10.0
    assert authority.peek() is None and authority._failing
    assert _wait_for(lambda: _pid_gone(grandchild), timeout=5.0)
    assert authority._child is None


def test_cleanup_never_signals_a_process_that_reused_the_fetch_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import companion

    authority = ControlAuthority(command=_SLOW_COMMAND)
    assert authority.current() is None
    child = _wait_for_child(authority)
    # The child is registered before its start-identity probe completes.
    assert _wait_for(lambda: authority._child_token is not None, timeout=10.0)
    birth = authority._child_token
    assert birth is not None and birth == companion.process_start_token(child.pid)
    signals: list[tuple[Any, ...]] = []

    def record(*args: Any, **kwargs: Any) -> None:
        signals.append(args)

    # The original child is "gone" and its PID now belongs to a replacement
    # with a different start identity: cleanup must not signal it.
    with monkeypatch.context() as patched:
        patched.setattr(companion, "process_start_token", lambda pid: f"replacement-{birth}")
        patched.setattr("agent_dispatch.procutil.os.killpg", record, raising=False)
        patched.setattr("agent_dispatch.procutil.os.kill", record)
        patched.setattr("agent_dispatch.procutil.subprocess.run", record)
        patched.setattr(child, "terminate", lambda: record("terminate"))
        patched.setattr(child, "kill", lambda: record("kill"))
        authority.close(timeout=0.2)
    assert signals == []
    assert child.poll() is None  # the "replacement" was left alone
    child.kill()
    child.wait(5)
    assert authority.wait_for_fetch(10.0)


def test_close_during_identity_probe_reaps_the_registered_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import companion

    probing = threading.Event()
    release = threading.Event()

    def slow_probe(pid: int) -> str | None:
        probing.set()
        release.wait(30)  # a slow macOS ``ps`` probe
        return "late-identity"

    monkeypatch.setattr(companion, "process_start_token", slow_probe)
    authority = ControlAuthority(command=_SLOW_COMMAND)
    try:
        assert authority.current() is None
        assert probing.wait(10)
        child = authority._child  # registered before the probe finished
        assert child is not None and authority._child_token is None
        started = time.monotonic()
        authority.close(timeout=0.5)
        assert time.monotonic() - started < 5.0
        assert child.poll() is not None  # terminated and reaped, not stranded
    finally:
        release.set()
    assert authority.wait_for_fetch(10.0)
    assert authority._child is None and authority.current() is None


def test_close_during_timeout_cleanup_waits_for_it_without_resignaling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import control_authority

    real_settle = control_authority._settle_tree
    settling = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def gated_settle(child: subprocess.Popen[str], token: str | None, grace: float) -> None:
        calls.append(threading.current_thread().name)
        settling.set()
        release.wait(30)  # timeout cleanup still in progress (e.g. a slow probe)
        real_settle(child, token, grace)

    monkeypatch.setattr(control_authority, "FETCH_TIMEOUT", 0.3)
    monkeypatch.setattr(control_authority, "_settle_tree", gated_settle)
    authority = ControlAuthority(command=_SLOW_COMMAND)
    assert authority.current() is None
    child = _wait_for_child(authority)
    assert settling.wait(10)  # the fetch thread claimed cleanup on timeout
    closer = threading.Thread(target=authority.close, kwargs={"timeout": 0.5})
    try:
        closer.start()
        closer.join(1.0)
        assert closer.is_alive()  # close() waits for the owner's cleanup
        assert child.poll() is None and authority._child is child
    finally:
        release.set()
    started = time.monotonic()
    closer.join(20)
    assert not closer.is_alive() and time.monotonic() - started < 10.0
    assert child.poll() is not None  # reaped before close() returned
    assert calls == ["control-authority-fetch"]  # signaled once, by its owner
    assert authority._child is None and authority.wait_for_fetch(5.0)
