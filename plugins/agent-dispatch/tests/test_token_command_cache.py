"""In-memory TTL cache for ``*_TOKEN_COMMAND`` / ``*_CAPABILITY_COMMAND`` fetches.

A long-lived client resolves its credentials on every coordinator operation;
without the cache each resolution re-runs the fetch subprocess.
"""

from __future__ import annotations

import json
import subprocess
import threading

import httpx
import pytest

from agent_dispatch import config, token_cache
from agent_dispatch.client import DispatchClient, DispatchError


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(token_cache, "_clock", fake)
    return fake


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Count fetch subprocesses; each run prints ``<command>-<n>``."""
    # Direct values take precedence over their commands; keep ambient ones out.
    for var in (
        "AGENT_DISPATCH_CONTROL_TOKEN",
        "AGENT_DISPATCH_SHARED_TOKEN",
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN",
        "AGENT_DISPATCH_PRODUCER_CAPABILITY",
    ):
        monkeypatch.delenv(var, raising=False)
    calls: list[str] = []

    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv[0])
        stdout = "" if argv[0] == "fail" else f"{argv[0]}-{len(calls)}\n"
        return subprocess.CompletedProcess(argv, 0 if stdout else 1, stdout, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def test_repeat_within_ttl_reuses_the_result(clock: _Clock, runs: list[str]) -> None:
    assert config.run_token_command("tok") == "tok-1"
    clock.now += token_cache.DEFAULT_TTL_SECONDS - 1
    assert config.run_token_command("tok") == "tok-1"
    assert runs == ["tok"]


def test_expiry_refetches(clock: _Clock, runs: list[str]) -> None:
    assert config.run_token_command("tok") == "tok-1"
    clock.now += token_cache.DEFAULT_TTL_SECONDS
    assert config.run_token_command("tok") == "tok-2"
    assert runs == ["tok", "tok"]


def test_failures_are_never_cached(clock: _Clock, runs: list[str]) -> None:
    assert config.run_token_command("fail") is None
    assert config.run_token_command("fail") is None
    assert runs == ["fail", "fail"]


def test_commands_are_cached_independently(clock: _Clock, runs: list[str]) -> None:
    assert config.run_token_command("a") == "a-1"
    assert config.run_token_command("b") == "b-2"
    assert config.run_token_command("a") == "a-1"
    assert config.run_token_command("b") == "b-2"
    assert runs == ["a", "b"]


def test_forget_presented_evicts_only_exact_values(clock: _Clock, runs: list[str]) -> None:
    config.run_token_command("a")
    config.run_token_command("b")
    token_cache.forget_presented(["a-1", "b-2-admin", "b-"])
    assert config.run_token_command("a") == "a-3"
    assert config.run_token_command("b") == "b-2"
    assert runs == ["a", "b", "a"]


@pytest.mark.parametrize("ttl", ["0", "-5"])
def test_non_positive_ttl_disables_caching(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, runs: list[str], ttl: str,
) -> None:
    monkeypatch.setenv(token_cache.TTL_ENV, ttl)
    assert config.run_token_command("tok") == "tok-1"
    assert config.run_token_command("tok") == "tok-2"


@pytest.mark.parametrize("ttl", ["soon", "nan", "inf"])
def test_invalid_ttl_uses_default(monkeypatch: pytest.MonkeyPatch, ttl: str) -> None:
    monkeypatch.setenv(token_cache.TTL_ENV, ttl)
    assert token_cache.ttl_seconds() == token_cache.DEFAULT_TTL_SECONDS


def test_detailed_variant_stays_uncached(clock: _Clock, runs: list[str]) -> None:
    assert config.run_token_command_detailed("tok") == ("tok-1", None)
    assert config.run_token_command_detailed("tok") == ("tok-2", None)


def test_concurrent_first_use_runs_the_command_once(clock: _Clock) -> None:
    started = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def fetch() -> str:
        calls.append(1)
        started.set()
        release.wait(5)
        return "value"

    results: list[str | None] = []
    threads = [
        threading.Thread(target=lambda: results.append(token_cache.cached_fetch("cmd", fetch)))
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    started.wait(5)
    release.set()
    for thread in threads:
        thread.join(5)
    assert results == ["value"] * 4
    assert len(calls) == 1


def test_concurrent_callers_share_one_failed_fetch(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock,
) -> None:
    joined = threading.Semaphore(0)

    class _Done(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            joined.release()
            return super().wait(timeout)

    class _Flight(token_cache._Flight):
        def __init__(self) -> None:
            super().__init__()
            self.done = _Done()

    monkeypatch.setattr(token_cache, "_Flight", _Flight)
    started = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def fetch() -> str | None:
        calls.append(1)
        started.set()
        release.wait(5)
        return None

    results: list[str | None] = []
    leader = threading.Thread(target=lambda: results.append(token_cache.cached_fetch("cmd", fetch)))
    leader.start()
    assert started.wait(5)
    waiters = [
        threading.Thread(target=lambda: results.append(token_cache.cached_fetch("cmd", fetch)))
        for _ in range(3)
    ]
    for thread in waiters:
        thread.start()
    for _ in waiters:
        assert joined.acquire(timeout=5)
    release.set()
    for thread in [leader, *waiters]:
        thread.join(5)
    assert results == [None] * 4
    assert len(calls) == 1
    assert token_cache.cached_fetch("cmd", fetch) is None
    assert len(calls) == 2


def test_rejection_during_refresh_is_not_republished(clock: _Clock) -> None:
    started = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def fetch() -> str:
        calls.append(1)
        started.set()
        release.wait(5)
        return "stale"

    results: list[str | None] = []
    refresh = threading.Thread(target=lambda: results.append(token_cache.cached_fetch("cmd", fetch)))
    refresh.start()
    assert started.wait(5)
    token_cache.forget_presented(["stale"])
    release.set()
    refresh.join(5)
    assert results == ["stale"]
    assert token_cache.cached_fetch("cmd", fetch) == "stale"
    assert len(calls) == 2


def _client(status: int, *, token: str | None = None) -> DispatchClient:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"detail": "rejected"} if status >= 400 else {"ok": True})

    return DispatchClient("http://coordinator.test", token=token, transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_bearer_is_refetched_next_use(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, runs: list[str], status: int,
) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_TOKEN_COMMAND", "shared")
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND", "control")
    bearer = config.shared_token()
    config.shared_control_token()
    with _client(status, token=bearer) as client, pytest.raises(DispatchError):
        client.health()
    assert config.shared_token() == "shared-3"
    assert config.shared_control_token() == "control-2"
    assert runs == ["shared", "control", "shared"]


@pytest.mark.parametrize("ensure_ascii", [True, False])
def test_rejected_body_capability_is_refetched_next_use(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, runs: list[str], ensure_ascii: bool,
) -> None:
    # Non-ASCII and quoted, so the JSON body escapes it either way.
    monkeypatch.setenv("AGENT_DISPATCH_PRODUCER_CAPABILITY_COMMAND", 'cap\u00e9\\"x')
    capability = config.producer_capability()
    assert capability == 'cap\u00e9"x-1'
    body = json.dumps({"producer_capability": capability}, ensure_ascii=ensure_ascii)
    with _client(403) as client:
        response = client._http.post("/tasks", content=body.encode())
    assert response.status_code == 403
    assert config.producer_capability() == 'cap\u00e9"x-2'


def test_rejected_bearer_spares_a_cached_prefix(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, runs: list[str],
) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_TOKEN_COMMAND", "shared")
    cached = config.shared_token()
    assert cached == "shared-1"
    with _client(401, token=cached + "-admin") as client, pytest.raises(DispatchError):
        client.health()
    assert config.shared_token() == cached
    assert runs == ["shared"]


def test_accepted_request_keeps_the_cache(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, runs: list[str],
) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "control")
    bearer = config.client_control_token()
    with _client(200, token=bearer) as client:
        client.health()
    assert config.client_control_token() == "control-1"
    assert runs == ["control"]
