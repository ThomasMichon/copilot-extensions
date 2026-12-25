"""Exercise the running watcher against one shared, clock-driven read budget."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from agent_pull_requests import read_allowance, repository_native, watch_local, watch_provider, watch_service
from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.snapshot_batch_native import CHECK_IDENTITY
from agent_pull_requests.snapshot_batch_state import PROTOCOL as BATCH_PROTOCOL
from agent_pull_requests.snapshot_batch_state import BatchAdmission, scope
from agent_pull_requests.watch_observer import NativeObservationBinding
from agent_pull_requests.watch_replay_store import ReplayStore
from agent_pull_requests.watch_service import WatchService

WINDOW = 1800
START = 2_000_000_000
INTERVAL = 180
Mode = Literal["partition", "hard_cap"]
Stage = Literal["partition", "exhausted", "midpoint", "pre_retry", "recovered"]
StatusCheck = Callable[[WatchService, int, Stage], Awaitable[None]]
Document = dict[str, Any]


@dataclass
class Clock:
    now: int = START

    def __call__(self) -> int:
        return self.now


@dataclass(frozen=True)
class Read:
    instant: int
    provider: str
    lane: str
    numbers: tuple[int, ...] = ()


class RollingWindowAdmission:
    def __init__(self, clock: Clock, *, cap: int, rebuild_threshold: int) -> None:
        self.clock = clock
        self.cap = cap
        self.rebuild_threshold = rebuild_threshold
        self.grants: list[Read] = []
        self.previews: list[Read] = []
        self.launches: list[Read] = []
        self.native_refusals: list[Read] = []
        self.race: tuple[str, str] | None = None

    def _request(self, read: Read, *, charge: bool) -> Document:
        active = [grant for grant in self.grants if grant.instant > read.instant - WINDOW]
        reason = (
            "rolling_request_cap_exceeded" if len(active) >= self.cap
            else "allowance_partition" if read.lane == "rebuild" and len(active) >= self.rebuild_threshold
            else ""
        )
        if charge and not reason:
            self.grants.append(read)
        return {
            "protocol": read_allowance.PROTOCOL, "allowed": not reason, "reason": reason,
            "retry_at": active[0].instant + WINDOW if reason else None,
        }

    def seed(self, count: int) -> None:
        for _ in range(count):
            assert self._request(Read(self.clock(), "other", "watch"), charge=True)["allowed"]

    def preview(self, argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        executable, provider, option, lane, preview = argv
        assert (executable, option, preview) == (sys.executable, "--read-class", "--preview")
        read = Read(self.clock(), provider, lane)
        self.previews.append(read)
        decision = self._request(read, charge=False)
        if decision["allowed"] and (provider, lane) == self.race:
            self.race = None
            self.seed(1)  # Another caller charges the last slot after an allowed preview.
        return reply(argv, decision)

    def launch(self, argv: list[str], numbers: tuple[int, ...]) -> tuple[Read, Document]:
        executable, provider, option, lane = json.loads(argv[argv.index("--credential-command") + 1])
        assert (executable, option) == (sys.executable, "--read-class")
        assert "--read-admission" in argv
        read = Read(self.clock(), provider, lane, numbers)
        self.launches.append(read)
        decision = self._request(read, charge=True)
        if not decision["allowed"]:
            self.native_refusals.append(read)
        return read, decision

    def assert_bounded(self) -> None:
        for grant in self.grants:
            assert sum(grant.instant - WINDOW < other.instant <= grant.instant
                       for other in self.grants) <= self.cap


def reply(argv: list[str], body: Document, *, code: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, code, json.dumps(body), "")


def identities() -> tuple[RepositoryIdentity, ...]:
    return (
        RepositoryIdentity("test", "github", "https://api.github.com", "reader", "example/github"),
        RepositoryIdentity("test", "gitea", "https://forge.invalid", "reader", "example/gitea"),
    )


class SyntheticNative:
    def __init__(
        self, admission: RollingWindowAdmission, repos: Iterable[RepositoryIdentity],
        *, on_github_batch_entry: Callable[[], None] | None = None,
    ) -> None:
        self.admission = admission
        self.repos = {repo.provider: repo for repo in repos}
        self.open_numbers = {provider: list(range(1, 7)) for provider in self.repos}
        self._on_github_batch_entry = on_github_batch_entry

    def _snapshot(self, provider: str, number: int) -> Document:
        identity = self.repos[provider]
        closed = number not in self.open_numbers[provider]
        return {
            "schema": "agent-worktrees.pr-snapshot", "version": 1, "provider": provider,
            "api_base": identity.endpoint, "repo": identity.repo, "pr": number,
            "pr_state": "closed" if closed else "open", "merged": closed, "mergeable": None,
            "head_sha": "a" * 40, "base_sha": "b" * 40, "base_ref": "main", "draft": False,
            "checks_state": "none", "checks_complete": True, "reviews_complete": True,
            "title": "Example pull request",
        }

    def repository(self, argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "--contract" in argv:
            return reply(argv, {
                "protocol": "agent-worktrees.pr-inventory/v1", "providers": list(self.repos),
                "credential": "observe/per-request", "effects": "none", "snapshot_request_budget": 64,
                "snapshot_capture_bytes": 1_048_584, "read_admission": "agent-worktrees.pr-read-admission/v1",
                "snapshot_batch": {
                    "protocol": BATCH_PROTOCOL, "command": ["pr-watch", "snapshot-batch"],
                    "providers": ["github"], "api_bases": ["https://api.github.com"],
                    "source_config_api_bases": ["https://github.com", "https://api.github.com"],
                    "credential": "observe/per-request", "effects": "query-only", "scalar_default": "unchanged",
                    "check_identity": CHECK_IDENTITY, "caller_backoff_persistence_required": True,
                    "requires_binary_qualification": True, "max_members": 10, "page_size": 100,
                    "max_query_nodes": 8192, "expected_query_cost": 1, "max_requests": 64,
                    "capture_bytes": 1_048_576,
                },
            })
        if argv[1:3] == ["pr-watch", "inventory"]:
            read, decision = self.admission.launch(argv, ())
            assert read.lane == "inventory"
            repo = self.repos[read.provider]
            assert argv[3] == repo.repo
            assert decision["allowed"]
            return reply(argv, {
                "schema": "agent-worktrees.pr-inventory", "version": 1, "provider": repo.provider,
                "api_base": repo.endpoint, "repo": repo.repo, "numbers": self.open_numbers[repo.provider],
                "outcome": "complete", "pages": 1, "error": "", "max_pages": 4, "max_pulls": 200,
            })
        assert argv[1:3] == ["pr-watch", "snapshot-batch"]
        if self._on_github_batch_entry is not None:
            self._on_github_batch_entry()
        numbers = tuple(int(number) for number in argv[4:argv.index("--config")])
        read, decision = self.admission.launch(argv, numbers)
        assert read.provider == "github"
        allowed = bool(decision["allowed"])
        reason = "" if allowed else "local-admission-deferred"
        return reply(argv, {
            "schema": "agent-worktrees.pr-snapshot-batch", "version": 1, "provider": "github",
            "api_base": "https://api.github.com", "endpoint": "https://api.github.com/graphql",
            "repo": self.repos["github"].repo,
            "results": [{
                "pr": number, "outcome": "complete" if allowed else "unavailable", "reason": reason,
                "snapshot": self._snapshot("github", number) if allowed else None,
            } for number in numbers],
            "quota": {"cost": 1, "remaining": 99, "reset_at": "2099-01-01T00:00:00Z"} if allowed else None,
            "backoff": None, "credential_acquisitions": 1, "query_attempts": 1,
            "validated_primary_points": int(allowed), "stop_reason": reason,
            **({} if allowed else {"read_deferral": decision}),
        })

    def scalar(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        assert argv[1:3] == ["pr-watch", "snapshot"]
        number = int(argv[4])
        read, decision = self.admission.launch(argv, (number,))
        assert read.provider == "gitea"
        return (reply(argv, self._snapshot(read.provider, number)) if decision["allowed"]
                else reply(argv, decision, code=3))


class LocalConnector:
    def __init__(self, **_kwargs: object) -> None:
        self.connected = asyncio.Event()

    async def run(self, stop: asyncio.Event) -> None:
        self.connected.set()
        await stop.wait()


class Cadence:
    """Release each poll or coalesced wake while honoring virtual deadlines and cooldowns."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.parked: asyncio.Queue[None] = asyncio.Queue()
        self.advance: asyncio.Queue[bool | None] = asyncio.Queue()
        self.next_deadline: int = clock() + INTERVAL
        self.cooldowns: list[float] = []

    async def wait(
        self, tasks: set[asyncio.Task[None]], *, timeout: float | None = None,
        return_when: str = asyncio.ALL_COMPLETED,
    ) -> tuple[set[asyncio.Task[None]], set[asyncio.Task[None]]]:
        expect_wake = None
        if timeout == INTERVAL and return_when == asyncio.FIRST_COMPLETED:
            self.next_deadline = self.clock() + INTERVAL
            self.parked.put_nowait(None)
            expect_wake = await self.advance.get()
            if expect_wake is False:
                assert self.clock() >= self.next_deadline, "poll released before its virtual deadline"
            timeout = 0
        done, pending = await asyncio.wait(tasks, timeout=timeout, return_when=return_when)
        if expect_wake is not None:
            assert bool(done) is expect_wake, "expected a webhook wake or the normal poll deadline"
        return done, pending

    async def wait_for(self, awaitable: Awaitable[Any], timeout: float | None) -> Any:
        task: asyncio.Task[Any] = asyncio.ensure_future(awaitable)
        try:
            done, _ = await asyncio.wait({task}, timeout=0)
            if done:
                return task.result()
            if timeout is not None and timeout > 0:
                self.cooldowns.append(timeout)
                self.clock.now += int(timeout) if float(timeout).is_integer() else int(timeout) + 1
            raise asyncio.TimeoutError
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def wait_for_cycle(self, observer: asyncio.Task[None]) -> None:
        parked = asyncio.create_task(self.parked.get())
        try:
            done, _ = await asyncio.wait(
                {parked, observer}, timeout=5.0, return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                pytest.fail("observation did not reach its next scheduled turn before timeout")
            if observer.done():
                observer.result()
                pytest.fail("observation exited before its next scheduled turn")
        finally:
            if not parked.done():
                parked.cancel()
                await asyncio.gather(parked, return_exceptions=True)

    async def next_cycle(self, observer: asyncio.Task[None], *, webhook: bool = False) -> None:
        self.advance.put_nowait(webhook)
        await self.wait_for_cycle(observer)


def burst(service: WatchService, repos: Iterable[RepositoryIdentity], *, number: int) -> None:
    assert not service.notify_refresh("example")["coalesced"]
    for _ in range(8):
        assert service.notify_refresh("example")["coalesced"]
    for repo in repos:
        for attempt in range(8):
            result = service.notify_refresh_hint("example", repo.key, number)
            assert result["accepted"]
            if attempt:
                assert result["coalesced"]


def rows(service: WatchService) -> dict[str, Document]:
    return {row["provider"]: row for row in service.passive_coverage()}


def deferrals(service: WatchService) -> dict[tuple[str, str], tuple[str, int]]:
    return {
        (row["provider"], row["class"]): (row["reason"], row["retry_at"])
        for row in service.status()["read_deferrals"]
    }


def assert_no_pre_send_work(
    admission: RollingWindowAdmission, holds: Mapping[tuple[str, str], tuple[str, int]], *, held_since: int,
) -> None:
    for (provider, lane), (_, retry) in holds.items():
        assert not any(
            (read.provider, read.lane) == (provider, lane) and held_since < read.instant < retry
            for read in admission.previews + admission.launches
        )


async def exercise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: Mode, check: StatusCheck | None = None,
) -> None:
    clock = Clock()
    cadence = Cadence(clock)
    partition = mode == "partition"
    admission = RollingWindowAdmission(
        clock, cap=280 if partition else 100, rebuild_threshold=150 if partition else 100,
    )
    admission.seed(145 if partition else 94)
    repos = identities()
    store = ReplayStore(
        tmp_path, "test", clock=clock, repository_cache=True, repository_continuing=True,
        github_snapshot_batches=True,
    )
    store.provision()
    assert json.loads(store.path.read_bytes())["repository_cache"]["repositories"] == []
    fence_checked_at_entry: list[int] = []

    def assert_fence_pending_at_entry() -> None:
        assert not BatchAdmission(store).allowed(scope(repos[0]), query=True, expires_at=clock() + 60)
        fence_checked_at_entry.append(clock())

    native = SyntheticNative(admission, repos, on_github_batch_entry=assert_fence_pending_at_entry)
    fence_begins: list[tuple[int, str]] = []
    original_begin = BatchAdmission.begin

    def traced_begin(self_admission: BatchAdmission, *args: Any, **kwargs: Any) -> str | None:
        pending = original_begin(self_admission, *args, **kwargs)
        if pending is not None:
            fence_begins.append((clock(), pending))
        return pending

    monkeypatch.setattr(BatchAdmission, "begin", traced_begin)
    monkeypatch.setattr(read_allowance, "run_observation_command", admission.preview)
    monkeypatch.setattr(repository_native, "run_command", native.repository)
    monkeypatch.setattr(watch_provider, "_run_native", native.scalar)
    monkeypatch.setattr(watch_local, "LocalIngress", LocalConnector)
    monkeypatch.setattr(watch_service, "asyncio", SimpleNamespace(**{
        **vars(asyncio), "wait": cadence.wait, "wait_for": cadence.wait_for,
    }))
    monkeypatch.setattr(watch_service, "time", SimpleNamespace(monotonic=clock))
    config = read_allowance.ReadAllowanceConfig(3 if partition else 1)
    observations = tuple(NativeObservationBinding(
        repo.key, repo.repo, sys.executable, (sys.executable,), (sys.executable, repo.provider),
        repo, str(tmp_path / "native.json"), BATCH_PROTOCOL if repo.provider == "github" else None,
        read_allowance=config,
    ) for repo in repos)
    service = WatchService(
        store, fleet=None, gateway=None, slot=None, bindings=(), observations=observations,
        gateway_origin=None, access_token_callback=None, proof_key=None, authority=lambda: clock() + 60,
        checkpoint=lambda: None, local_socket=tmp_path / "watch.sock", interval=INTERVAL,
        native_read_concurrency=1, native_read_burst_limit=16, passive_status=True,
    )
    await service.start()
    observer = service._tasks[1]
    try:
        await cadence.wait_for_cycle(observer)
        assert service.passive_live() and service.passive_connector_ready()
        assert service.status()["writer_held"]
        assert {row["provider"] for row in service.passive_coverage()} == {"github", "gitea"}
        assert all(not row["complete"] and row["backlog"] > 0 for row in rows(service).values())
        cursor = tmp_path / "read-rebuild-cursor.json"
        durable = cursor.read_bytes()
        assert json.loads(durable)["key"][0] in {repo.key for repo in repos}
        assert BatchAdmission(store).allowed(scope(repos[0]), query=True, expires_at=clock() + 60)

        if not partition:
            for numbers in native.open_numbers.values():
                numbers.remove(6)
            admission.race = ("github", "watch")
        clock.now = START + 10
        burst(service, repos, number=5)
        await cadence.next_cycle(observer, webhook=True)
        # Healthy burst honors min_wake_interval (15s after START).
        first_burst_cycle = START + 15
        assert clock() == first_burst_cycle and cadence.cooldowns[-1] == 5
        assert not service.observer.last_cycle_needs_hint_followup
        assert {read.provider for read in admission.launches if read.instant == first_burst_cycle
                and read.lane == "inventory"} == {"github", "gitea"}
        first_holds = deferrals(service)

        clock.now = cadence.next_deadline
        second_cycle = clock()
        await cadence.next_cycle(observer)
        assert_no_pre_send_work(admission, first_holds, held_since=first_burst_cycle)
        retry = START + WINDOW
        expected_rebuild = {
            (repo.provider, "rebuild"): ("allowance_partition" if partition
                                         else "rolling_request_cap_exceeded", retry)
            for repo in repos
        }
        held = deferrals(service)
        assert {key: value for key, value in held.items() if key[1] == "rebuild"} == expected_rebuild
        assert cursor.read_bytes() == durable
        assert BatchAdmission(store).allowed(scope(repos[0]), query=True, expires_at=clock() + 60)
        if partition:
            assert all(not row["complete"] and row["backlog"] > 0 for row in rows(service).values())
            assert all(row["watermark"] == second_cycle for row in rows(service).values())
        else:
            assert set(held) == {(repo.provider, lane) for repo in repos
                                 for lane in ("inventory", "watch", "rebuild", "reconcile")}
            assert all(value == ("rolling_request_cap_exceeded", retry) for value in held.values())
            assert not service.status()["ready"] and service.observer.has_pending_refresh_hints()
            refusal, = admission.native_refusals
            assert (refusal.instant, refusal.provider, refusal.lane) == (first_burst_cycle, "github", "watch")
            assert 5 in refusal.numbers
            assert all(row["limiting_reason"] == "local_admission" and row["next_eligible_at"] == retry
                       for row in rows(service).values())
        if check is not None:
            await check(service, clock(), "partition" if partition else "exhausted")

        for burst_index in range(2):
            expected_wake = (
                clock() + 15 if partition else cadence.next_deadline
            )
            clock.now += 10
            expected_cooldown = expected_wake - clock()
            burst(service, repos, number=6 if partition else 4)
            await cadence.next_cycle(observer, webhook=True)
            assert clock() == expected_wake and cadence.cooldowns[-1] == expected_cooldown
            assert not service.observer.last_cycle_needs_hint_followup
            assert deferrals(service) == held
            assert_no_pre_send_work(admission, held, held_since=second_cycle)
            if partition:
                assert {provider for provider, row in rows(service).items()
                        if row["watermark"] == clock()} == {"github", "gitea"}
                if burst_index == 0:
                    assert {read.provider for read in admission.grants if read.instant == clock()
                            and read.lane == "watch" and 6 in read.numbers} == {"github", "gitea"}
            else:
                assert service.observer.has_pending_refresh_hints()
                assert not service.status()["ready"]

        midpoint_checked = False
        while cadence.next_deadline < retry:
            clock.now = cadence.next_deadline
            await cadence.next_cycle(observer)
            assert deferrals(service) == held
            assert_no_pre_send_work(admission, held, held_since=second_cycle)
            if partition:
                assert {provider for provider, row in rows(service).items()
                        if row["watermark"] == clock()} == {"github", "gitea"}
            else:
                assert not service.status()["ready"]
            if check is not None and not midpoint_checked and clock() >= START + WINDOW // 2:
                midpoint_checked = True
                await check(service, clock(), "midpoint")
        assert midpoint_checked or check is None

        # Sample pre-retry state passively at retry - 1 without forcing a premature poll.
        clock.now = retry - 1
        assert deferrals(service) == held
        assert_no_pre_send_work(admission, held, held_since=second_cycle)
        if check is not None:
            await check(service, clock(), "pre_retry")
        assert service.webhook_status()["accepted"] == 3
        assert service.webhook_status()["coalesced"] == 24
        assert cursor.read_bytes() == durable

        turnover = cadence.next_deadline
        assert turnover >= retry
        for _ in range(12):
            clock.now = cadence.next_deadline
            await cadence.next_cycle(observer)  # First eligible scheduled poll, no restart.
            if all(row["complete"] for row in rows(service).values()):
                break
        coverage = rows(service)
        assert cursor.read_bytes() != durable
        assert service.status()["ready"] and service.status()["writer_held"]
        assert service.passive_live() and service.passive_connector_ready()
        assert service.status()["read_deferrals"] == []
        assert not service.observer.has_pending_refresh_hints()
        for row in coverage.values():
            assert row["complete"] and row["outcome"] == "complete" and row["backlog"] == 0
            assert row["watermark"] >= turnover
            assert row["limiting_reason"] is None and row["next_eligible_at"] is None
        if not partition:
            for lane in ("inventory", "watch", "reconcile"):
                assert {read.provider for read in admission.grants
                        if read.instant == turnover and read.lane == lane} == {"github", "gitea"}
        assert any(read.instant == turnover and read.lane == "rebuild" for read in admission.grants)
        assert {read.provider for read in admission.grants
                if read.instant >= turnover and read.lane == "rebuild"} == {"github", "gitea"}
        rebuild_per_cycle: dict[int, int] = {}
        for read in admission.launches:
            if read.lane == "rebuild":
                rebuild_per_cycle[read.instant] = rebuild_per_cycle.get(read.instant, 0) + len(read.numbers)
        assert config.rebuild_batch_size is not None and rebuild_per_cycle
        assert all(count <= config.rebuild_batch_size for count in rebuild_per_cycle.values())
        rebuilt = [(read.provider, number) for read in admission.grants if read.lane == "rebuild"
                   for number in read.numbers]
        assert len(rebuilt) == len(set(rebuilt))
        github_batch_instants = [
            read.instant for read in admission.launches
            if read.provider == "github" and read.lane != "inventory"
        ]
        assert [instant for instant, _ in fence_begins] == github_batch_instants
        assert fence_checked_at_entry == github_batch_instants
        if partition:
            assert any(
                read.instant == first_burst_cycle and read.provider == "github" and read.lane == "rebuild"
                for read in admission.previews
            )
            assert not any(
                read.instant == first_burst_cycle and read.provider == "github" and read.lane == "rebuild"
                for read in admission.launches
            )
        else:
            assert first_burst_cycle in fence_checked_at_entry
        assert BatchAdmission(store).allowed(scope(repos[0]), query=True, expires_at=clock() + 60)
        admission.assert_bounded()
        if check is not None:
            await check(service, clock(), "recovered")
    finally:
        cadence.advance.put_nowait(None)
        await service.close(timeout=2)


@pytest.mark.parametrize("mode", ["partition", "hard_cap"])
def test_cold_watch_recovers_after_rolling_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: Mode,
) -> None:
    asyncio.run(exercise(tmp_path, monkeypatch, mode))
