"""On-demand control authority: configured-vs-available, backoff, recovery."""
from __future__ import annotations

from pathlib import Path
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


def test_failure_is_not_cached_backoff_doubles_and_recovery_caches(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = Clock()
    fetch = FakeFetch()
    authority = _authority(fetch, clock)
    assert authority.current() is None
    assert fetch.calls == 1
    clock.now += 4.9
    assert authority.current() is None  # inside the 5s backoff: no fetch
    assert fetch.calls == 1
    clock.now += 0.2
    assert authority.current() is None
    assert fetch.calls == 2
    clock.now += 9.9
    assert authority.current() is None  # backoff doubled to 10s
    assert fetch.calls == 2
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "exited 1" in warnings[0].getMessage()

    fetch.value = "secret-control"
    clock.now += 0.2
    assert authority.current() == "secret-control"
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
        authority.current()
    calls = fetch.calls
    clock.now += 12.1
    authority.current()
    assert fetch.calls == calls + 1


def test_concurrent_callers_fetch_once() -> None:
    fetch = FakeFetch("control", delay=0.2)
    authority = _authority(fetch)
    results: list[str | None] = []
    threads = [
        threading.Thread(target=lambda: results.append(authority.current()))
        for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == ["control"] * 8
    assert fetch.calls == 1


def test_resolved_value_equal_to_data_token_is_rejected() -> None:
    fetch = FakeFetch("data")
    authority = _authority(fetch)
    authority.reject_value("data")
    assert authority.current() is None


def test_run_token_command_detailed_reports_reason_without_output() -> None:
    assert config.run_token_command_detailed("false") == (None, "exited 1")
    assert config.run_token_command_detailed("echo tok") == ("tok", None)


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
    return app, fetch, clock


def test_pool_publication_starts_while_vault_is_unavailable_then_recovers(
    pool_app: Any,
) -> None:
    app, fetch, clock = pool_app
    with TestClient(app) as api:
        assert api.get("/health", headers={"Authorization": "Bearer data"}).status_code == 200
        assert fetch.calls == 0  # startup never fetches
        # Data-bearer routes keep working while control is unavailable.
        assert api.get("/tasks", headers={"Authorization": "Bearer data"}).status_code == 200

        unavailable = api.get("/pool-catalog", headers={"Authorization": "Bearer control"})
        assert unavailable.status_code == 503
        assert "temporarily unavailable" in unavailable.text

        fetch.value = "control"
        clock.now += 60
        recovered = api.get("/pool-catalog", headers={"Authorization": "Bearer control"})
        assert recovered.status_code == 200, recovered.text
        wrong = api.get("/pool-catalog", headers={"Authorization": "Bearer nope"})
        assert wrong.status_code == 401


def test_control_route_reports_retryable_unavailability_without_data_token(
    tmp_path: Path,
) -> None:
    fetch = FakeFetch()
    clock = Clock()
    app = create_app(
        TaskQueue(str(tmp_path / "q.db")), control_token=_authority(fetch, clock),
        enable_mcp=False,
    )
    with TestClient(app) as api:
        response = api.get("/pool-catalog", headers={"Authorization": "Bearer control"})
        assert response.status_code == 503
        detail = response.json()["detail"]
        assert detail["reason"] == "control_authority_temporarily_unavailable"
        assert detail["retryable"] is True
        fetch.value = "control"
        clock.now += 60
        response = api.get("/pool-catalog", headers={"Authorization": "Bearer control"})
        assert response.status_code == 200, response.text


def test_unconfigured_control_authority_keeps_not_configured_semantics(tmp_path: Path) -> None:
    app = create_app(TaskQueue(str(tmp_path / "q.db")), enable_mcp=False)
    with TestClient(app) as api:
        response = api.get("/pool-catalog", headers={"Authorization": "Bearer x"})
    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == "control_authority_not_configured"
    assert response.json()["detail"]["retryable"] is False
