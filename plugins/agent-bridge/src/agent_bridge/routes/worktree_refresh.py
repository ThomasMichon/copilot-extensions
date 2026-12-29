"""Owned refresh lifetime and evidence for the worktree memory projection."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Callable, Collection, Coroutine, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, TypeVar, cast

if TYPE_CHECKING:
    from ..agent_registry import AgentResolver
    from ..agent_registry_common import AgentConfig
    from ..reader_admission import ReaderAdmission

log = logging.getLogger("agent-bridge")

LIVE_WAIT_SECONDS = 10.0
SHUTDOWN_WAIT_SECONDS = 0.1
FRESH_SECONDS = 30.0
RETRY_SECONDS = 10.0
MAX_CRAWL_CONCURRENCY = 4
WORKTREE_TIMEOUT_SENTINEL = "worktree_owner_timeout"
_Row = TypeVar("_Row")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def freshness_fields(
    *,
    age: float | None,
    budget: float,
    last_attempt: str | None,
    last_success: str | None,
    in_flight: bool = False,
    healthy: bool = True,
) -> dict[str, Any]:
    return {
        "age_seconds": age,
        "last_attempt_at": last_attempt,
        "last_success_at": last_success,
        "in_flight": in_flight,
        "budget_s": budget,
        "state": "within_budget" if age is not None and age < budget
        else "refreshing_exceeded" if in_flight else "exceeded",
        "health": "degraded" if not healthy else "unknown" if age is None else "healthy",
    }


class ObservedRows(list[_Row]):
    """Compatible rows retaining the source's observation time."""

    def __init__(
        self, rows: list[_Row], observed: float | None, valid_until: float | None = None,
        *, diagnostic: str | None = None,
    ) -> None:
        super().__init__(rows)
        self.observed = observed
        self.valid_until = valid_until
        self.diagnostic = diagnostic


class DiscoveryReadError(ValueError):
    """A source could not establish a replacement inventory."""


def is_option_unsupported(stderr: str, option: str) -> bool:
    """Inspect rejected arguments, not flags merely printed in argparse usage."""
    for line in (stderr or "").splitlines():
        _, marker, rejected = line.partition("unrecognized arguments")
        if marker and option in rejected.lstrip(":").split():
            return True
    return False


def is_classify_unsupported(stderr: str) -> bool:
    """An older source explicitly rejected the optional classification flag."""
    return is_option_unsupported(stderr, "--classify")


def is_project_refresh_unsupported(stderr: str) -> bool:
    """An older Worktrees source lacks project-wide ``--current --refresh``."""
    return (
        is_option_unsupported(stderr, "--refresh")
        or "--refresh requires --worktree-id" in (stderr or "")
        or "worktrees-project-refresh-v1" in (stderr or "")
    )


def is_unacknowledged_current_roster(raw: str) -> bool:
    """Whether *raw* is a current-roster-v1 envelope without a project_refresh receipt."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return False
    return (
        isinstance(data, dict)
        and type(data.get("contract_version")) is int
        and data["contract_version"] == 1
        and isinstance(data.get("projection"), dict)
        and "project_refresh" not in data
    )


def failed_command_error_text(stdout: bytes, stderr_text: str) -> str:
    """Preserve bounded JSON error details from stdout when stderr is empty."""
    if stderr_text.strip() or not stdout:
        return stderr_text
    raw_out = stdout[:8192].decode(errors="replace").strip()
    try:
        payload = json.loads(raw_out)
    except json.JSONDecodeError:
        return stderr_text
    if isinstance(payload, dict):
        error_val = payload.get("error")
        if isinstance(error_val, str) and error_val.strip():
            return error_val[:4096]
    return stderr_text


async def run_project_refresh_source(
    run_cmd: Callable[..., Coroutine[Any, Any, tuple[str | None, str]]],
    observe: Callable[[str], list[_Row]],
    *,
    timeout: float,
    on_unsupported: Callable[[], None],
    on_supported: Callable[[], None],
) -> tuple[str, list[_Row]]:
    """Invoke ``list --json --current --refresh`` and classify capability support."""
    proj_raw, proj_stderr = await run_cmd(
        ["list", "--json", "--current", "--refresh"], timeout=timeout,
    )
    if proj_raw is None:
        if is_project_refresh_unsupported(proj_stderr):
            on_unsupported()
            raise DiscoveryReadError("source-refresh-unsupported")
        raise DiscoveryReadError("source-read-failed")
    try:
        observed = observe(proj_raw)
    except DiscoveryReadError as err:
        if str(err) == "source-refresh-unsupported":
            on_unsupported()
        raise
    on_supported()
    return proj_raw, observed


def validate_inventory(raw: str, *, fresh: bool = False) -> float | None:
    """Reject failed/partial/unknown envelopes before replacing good rows."""
    return inventory_window(raw, fresh=fresh)[0]


def inventory_window(
    raw: str, *, fresh: bool = False, read_started: float | None = None,
) -> tuple[float | None, float | None]:
    """Retain the source's absolute observation window without renewing it."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise DiscoveryReadError("source-malformed") from None
    observed = time.monotonic()
    valid_until = None
    if isinstance(data, dict):
        version = data.get("version", 1)
        if type(version) is not int:
            raise DiscoveryReadError("source-malformed")
        if version != 1:
            raise DiscoveryReadError("source-incompatible")
        if (
            data.get("error") or data.get("errors") or data.get("incomplete")
            or ("complete" in data and data["complete"] is not True)
            or ("ok" in data and data["ok"] is not True)
        ):
            raise DiscoveryReadError("source-incomplete")
        if data.get("availability") is not None:
            raise DiscoveryReadError("source-degraded")
        if "projection" in data or "contract_version" in data:
            if type(data.get("contract_version")) is not int:
                raise DiscoveryReadError("source-malformed")
            if data["contract_version"] != 1:
                raise DiscoveryReadError("source-incompatible")
            projection = data.get("projection")
            if (
                not isinstance(projection, dict)
                or projection.get("quality") != "current"
            ):
                raise DiscoveryReadError("source-incomplete")
            timestamp = projection.get("observed_at")
            if type(timestamp) not in (int, float) or not math.isfinite(cast(float, timestamp)):
                raise DiscoveryReadError("source-malformed")
            timestamp_value = cast(float, timestamp)
            age = time.time() - timestamp_value
            source_age = max(0.0, age)
            bound = FRESH_SECONDS
            freshness = projection.get("freshness")
            if freshness is not None:
                if (
                    not isinstance(freshness, dict)
                    or type(freshness.get("bound_s")) not in (int, float)
                    or not math.isfinite(freshness["bound_s"])
                    or freshness["bound_s"] <= 0
                    or type(freshness.get("refreshed_age_s")) not in (int, float)
                    or not math.isfinite(freshness["refreshed_age_s"])
                    or freshness["refreshed_age_s"] < 0
                ):
                    raise DiscoveryReadError("source-malformed")
                bound = freshness["bound_s"]
                read_elapsed = 0.0 if read_started is None else max(0.0, observed - read_started)
                source_age = max(source_age, freshness["refreshed_age_s"] + read_elapsed)
                if source_age >= bound:
                    raise DiscoveryReadError("source-stale")
            if timestamp_value < 0 or age < -1 or age >= bound:
                raise DiscoveryReadError("source-stale")
            if fresh:
                # Current-roster-v1 requires an explicit producer project_refresh
                # receipt; an unacknowledged projection read is not a live refresh.
                if "project_refresh" not in data:
                    raise DiscoveryReadError("source-refresh-unsupported")
                receipt = data["project_refresh"]
                proj_gen = projection.get("generation")
                proj_rev = projection.get("revision")
                req_id = receipt.get("request_id") if isinstance(receipt, dict) else None
                if (
                    data.get("ok") is not True
                    or not isinstance(receipt, dict)
                    or not isinstance(req_id, str)
                    or len(req_id) != 32
                    or any(c not in "0123456789abcdef" for c in req_id)
                    or not isinstance(proj_gen, str)
                    or not proj_gen
                    or receipt.get("generation") != proj_gen
                    or type(proj_rev) is not int
                    or type(receipt.get("revision")) is not int
                    or not (1 <= receipt["revision"] <= proj_rev)
                ):
                    raise DiscoveryReadError("source-malformed")
            observed -= source_age
            valid_until = observed + bound
        data = data.get("worktrees")
    if not isinstance(data, list) or any(
        not isinstance(row, dict)
        or not isinstance(row.get("id") or row.get("name"), str)
        or not (row.get("id") or row.get("name"))
        for row in data
    ):
        raise DiscoveryReadError("source-malformed")
    return observed, valid_until


def passive_inventory_window(
    raw: str, *, read_started: float | None = None,
) -> tuple[float | None, float | None, str | None]:
    """Retain compatible row identities without certifying degraded observations."""
    document = json.loads(raw)
    if isinstance(document, dict):
        if (
            type(document.get("version", 1)) is not int or document.get("version", 1) != 1
            or type(document.get("contract_version", 1)) is not int
            or document.get("contract_version", 1) != 1
        ):
            raise DiscoveryReadError("source-incompatible")
        inventory_window(json.dumps(document.get("worktrees")))
    else:
        inventory_window(raw)
    try:
        observed, valid_until = inventory_window(raw, read_started=read_started)
    except DiscoveryReadError as error:
        if str(error) not in {"source-stale", "source-degraded", "source-incomplete"}:
            raise
        return None, None, str(error)
    return observed, valid_until, None


@dataclass
class SourceEvidence:
    generation: int = 0
    updated: float | None = None
    diagnostic: str | None = None
    valid_until: float | None = None
    last_attempt_at: str | None = None
    last_success_at: str | None = None
    in_flight_epoch: int = -1
    in_flight_count: int = 0


def worktree_sources(resolver: AgentResolver | None) -> dict[str, AgentConfig]:
    """Read inventory contributions without granting their names agent authority."""
    if resolver is None:
        return {}
    return {**resolver.agents, **(getattr(resolver, "inventory_sources", None) or {})}


def worktree_source_token(resolver: AgentResolver | None) -> tuple[Any, ...]:
    """The configured identity of a worktree snapshot, without reconciling it."""
    if resolver is None:
        return id(resolver), ()
    from ..workspace_transport_identity import configured_binding

    return (id(resolver), tuple(
        (
            name, cfg.project, cfg.host, cfg.ssh_user, cfg.provider, cfg.ssh_environment,
            cfg.cwd, configured_binding(resolver, cfg),
        )
        for name, cfg in worktree_sources(resolver).items()
        if cfg.project and cfg.worktree_discovery
    ))


class WorktreeRefreshOwner:
    """One retained holder, independent of request and shutdown observation."""

    def __init__(self) -> None:
        self.epoch = 0
        self.generation = 0
        self.token: tuple[Any, ...] | None = None
        self.sources: dict[str, SourceEvidence] = {}
        self._admissions: dict[str, ReaderAdmission] = {}
        self._source_holders: dict[str, asyncio.Future[None]] = {}
        self._source_read_order: dict[str, int] = {}
        self._read_sequence = 0
        self._task_had_error: dict[asyncio.Task[Any], bool] = {}
        self.task: asyncio.Task[None] | None = None
        self._live_task: asyncio.Task[None] | None = None
        self._local_task: asyncio.Task[None] | None = None
        self._holder_epoch = 0
        self._queued_epoch = 0
        self._local_epoch = 0
        self._queued_live = False
        self._holder_live = False
        self._holder_scope: frozenset[str] | None = None
        self._queued_scope: frozenset[str] | None = None
        self._local_scope: frozenset[str] | None = None
        self.closed = False
        self.available = False
        self.initialized = False
        self.last_attempt: float | None = None
        self._last_local_attempt: float | None = None
        self.last_duration: float | None = None
        self.last_outcome: str | None = None
        self._warm_holder: asyncio.Task[None] | None = None
        self._warm_callbacks: set[asyncio.Task[None]] = set()

    def sync_sources(
        self, resolver: AgentResolver | None, rows: dict[str, list[_Row]],
        *unsupported: set[str],
    ) -> dict[str, list[_Row]]:
        eligible = [
            (name, cfg) for name, cfg in worktree_sources(resolver).items()
            if cfg.project and cfg.worktree_discovery
        ]
        token = worktree_source_token(resolver)
        kept = set()
        if self.token is not None and self.token[0] == token[0]:
            previous = {source[0]: source for source in self.token[1]}
            kept = {source[0] for source in token[1] if previous.get(source[0]) == source}
        evidence = {name: value for name, value in self.sources.items() if name in kept}
        admissions: dict[str, ReaderAdmission] = {}
        if self._admissions and kept:
            from ..reader_admission import ReaderAdmission

            admissions = {
                name: ReaderAdmission(
                    consecutive_overruns=value.consecutive_overruns,
                    retry_at=value.retry_at,
                    probing=False,
                    suppressed=value.suppressed,
                )
                for name, value in self._admissions.items()
                if name in kept
            }
        if self.bind(token, [name for name, _ in eligible], available=resolver is not None):
            self.sources.update(evidence)
            self._admissions.update(admissions)
            for verdicts in unsupported:
                verdicts.intersection_update(kept)
            return {name: entries for name, entries in rows.items() if name in kept}
        return rows

    def bind(self, token: tuple[Any, ...], names: list[str], *, available: bool) -> bool:
        if token == self.token:
            return False
        self.token = token
        self.epoch += 1
        self.sources = {name: SourceEvidence() for name in names}
        self._admissions = {}
        self._source_read_order = {}
        self.available = available
        self.initialized = False
        self.last_attempt = None
        self._last_local_attempt = None
        self.last_duration = None
        self.last_outcome = None
        return True

    def _admission(self, name: str) -> ReaderAdmission:
        admission = self._admissions.get(name)
        if admission is None:
            from ..reader_admission import ReaderAdmission

            admission = ReaderAdmission()
            self._admissions[name] = admission
        return admission

    def source_holder(self, name: str) -> asyncio.Future[None] | None:
        return self._source_holders.get(name)

    @contextmanager
    def hold_source(self, name: str) -> Iterator[None]:
        if name in self._source_holders:
            raise RuntimeError("Worktree discovery source already held")
        # Source rebinds fence publication, not the live holder.
        done = self._source_holders[name] = asyncio.get_running_loop().create_future()
        try:
            yield
        finally:
            del self._source_holders[name]
            done.set_result(None)

    def admit_source(self, name: str, *, epoch: int) -> bool:
        if not self.current(epoch):
            # A superseded-epoch coroutine cannot mutate current admission state;
            # let it finish under its existing epoch fences rather than faking
            # a circuit-open diagnostic for the replacement source.
            return True
        admitted = self._admission(name).admit(time.monotonic())
        if admitted and (source := self.sources.get(name)) is not None:
            source.last_attempt_at = utc_now()
            if source.in_flight_epoch != epoch:
                source.in_flight_count = 0
                source.in_flight_epoch = epoch
            source.in_flight_count += 1
        return admitted

    def complete_source(
        self, name: str, *, epoch: int, timed_out: bool, native_success: bool,
    ) -> None:
        if not self.current(epoch):
            return
        self._finish_source_read(name, epoch)
        self._admission(name).complete(
            time.monotonic(), timed_out=timed_out, native_success=native_success,
        )

    def cancel_source_probe(self, name: str, *, epoch: int) -> None:
        if not self.current(epoch):
            return
        self._finish_source_read(name, epoch)
        admission = self._admissions.get(name)
        if admission is not None:
            admission.probing = False

    def _finish_source_read(self, name: str, epoch: int) -> None:
        source = self.sources.get(name)
        if source is not None and source.in_flight_epoch == epoch and source.in_flight_count:
            source.in_flight_count -= 1

    def next_read_order(self) -> int:
        # Local and full crawls may admit reads in the same monotonic tick.
        self._read_sequence += 1
        return self._read_sequence

    def source_suppressed(self, name: str, *, now: float | None = None) -> bool:
        admission = self._admissions.get(name)
        if admission is None or admission.retry_at is None:
            return False
        current = time.monotonic() if now is None else now
        return current < admission.retry_at or admission.probing

    def source_probe_due(self, name: str, *, now: float | None = None) -> bool:
        admission = self._admissions.get(name)
        if admission is None or admission.retry_at is None or admission.probing:
            return False
        current = time.monotonic() if now is None else now
        return current >= admission.retry_at

    @property
    def pending(self) -> bool:
        return any(
            task is not None and not task.done()
            for task in (self.task, self._live_task, self._local_task)
        )

    def current(self, epoch: int) -> bool:
        return not self.closed and epoch == self.epoch

    @property
    def current_pending(self) -> bool:
        return any(
            task is not None and not task.done() and epoch == self.epoch
            for task, epoch in (
                (self.task, self._holder_epoch),
                (self._live_task, self._queued_epoch),
                (self._local_task, self._local_epoch),
            )
        )

    @staticmethod
    def _scope_covers(
        existing: frozenset[str] | None, requested: frozenset[str] | None,
    ) -> bool:
        if existing is None:
            return True
        if requested is None:
            return False
        return requested <= existing

    def _active_scope_covers(self, requested: frozenset[str] | None) -> bool:
        return any(
            task is not None and not task.done() and epoch == self.epoch
            and self._scope_covers(scope, requested)
            for task, epoch, scope in (
                (self.task, self._holder_epoch, self._holder_scope),
                (self._live_task, self._queued_epoch, self._queued_scope),
            )
        )

    def _active_local_scope_covers(self, requested: frozenset[str]) -> bool:
        return (
            self._local_task is not None
            and not self._local_task.done()
            and self._local_epoch == self.epoch
            and self._scope_covers(self._local_scope, requested)
        )

    def ensure(
        self,
        operation: Callable[[int], Coroutine[Any, Any, None]],
        *,
        live: bool = False,
        scope: frozenset[str] | None = None,
    ) -> asyncio.Task[None] | None:
        if self.closed or not self.available:
            return None
        previous: asyncio.Task[None] | None
        if self._live_task is not None and not self._live_task.done():
            previous, epoch, requested_live, requested_scope = (
                self._live_task, self._queued_epoch, self._queued_live, self._queued_scope,
            )
        elif self.task is not None and not self.task.done():
            previous, epoch, requested_live, requested_scope = (
                self.task, self._holder_epoch, self._holder_live, self._holder_scope,
            )
        elif scope is None and self._local_task is not None and not self._local_task.done():
            previous, epoch, requested_live, requested_scope = (
                self._local_task, self._local_epoch, False, self._local_scope,
            )
        else:
            previous, epoch, requested_live, requested_scope = (
                None, self._holder_epoch, False, None,
            )
        if previous is not None and not previous.done():
            if (
                epoch != self.epoch
                or (live and not requested_live)
                or not self._scope_covers(requested_scope, scope)
            ):
                epoch = self.epoch
                started = time.monotonic()

                async def after_previous_read() -> None:
                    try:
                        await asyncio.shield(previous)
                    except Exception:
                        # The previous holder logs its failure; its successor
                        # still has to establish current source evidence.
                        pass
                    if self.current(epoch):
                        holder = self._admit(
                            operation, epoch=epoch, live=live, scope=scope,
                        )
                        await asyncio.shield(holder)
                        if self.last_outcome == "partial":
                            current = asyncio.current_task()
                            if current is not None and current in self._task_had_error:
                                self._task_had_error[current] = True

                queued = asyncio.create_task(
                    after_previous_read(), name="worktree-refresh-wait",
                )
                self._live_task = queued
                self._queued_epoch = epoch
                self._queued_live = live
                self._queued_scope = scope
                self._observe(queued, epoch=epoch, started=started)
                return queued
            return previous
        return self._admit(operation, epoch=self.epoch, live=live, scope=scope)

    def _admit(
        self,
        operation: Callable[[int], Coroutine[Any, Any, None]],
        *,
        epoch: int,
        live: bool,
        scope: frozenset[str] | None = None,
    ) -> asyncio.Task[None]:
        started = time.monotonic()
        self.last_attempt = started
        task = asyncio.create_task(operation(epoch), name="worktree-discovery-refresh")
        self.task = task
        self._holder_epoch = epoch
        self._holder_live = live
        self._holder_scope = scope
        self._observe(task, epoch=epoch, started=started)
        return task

    def _observe(self, task: asyncio.Task[None], *, epoch: int, started: float) -> None:
        self._task_had_error[task] = False

        def finished(holder: asyncio.Task[None]) -> None:
            batch_had_error = self._task_had_error.pop(holder, False)
            # Retrieve failures even if every request abandoned its wait.
            error = None if holder.cancelled() else holder.exception()
            if error is not None:
                log.error("Worktree refresh failed", exc_info=(
                    type(error), error, error.__traceback__,
                ))
            if self.current(epoch):
                self.last_duration = time.monotonic() - started
                if holder.cancelled() or error is not None:
                    for source in self.sources.values():
                        source.diagnostic = "refresh-cancelled" if holder.cancelled() else "refresh-failed"
                    self.last_outcome = "failed"
                else:
                    self.last_outcome = (
                        "partial"
                        if batch_had_error or any(s.diagnostic for s in self.sources.values())
                        else "complete"
                    )
            # Only actual task completion permits the next admission.
            if self.task is holder:
                self.task = None
            if self._live_task is holder:
                self._live_task = None

        task.add_done_callback(finished)

    def needs_refresh(self, *, max_age: float = FRESH_SECONDS) -> bool:
        if self._active_scope_covers(None) or self.closed or not self.available:
            return False
        now = time.monotonic()
        if (
            self.last_attempt is not None
            and not self.current_pending
            and now - self.last_attempt < RETRY_SECONDS
        ):
            return False
        if not self.initialized:
            return True
        return any(
            not self.source_suppressed(name, now=now) and (
                self.source_probe_due(name, now=now)
                or source.updated is None or source.diagnostic is not None
                or (
                    now >= source.valid_until if source.valid_until is not None
                    else now - source.updated >= max_age
                )
            )
            for name, source in self.sources.items()
        )

    def needs_local_refresh(
        self, names: Collection[str], *, max_age: float = FRESH_SECONDS,
    ) -> bool:
        """Whether any local-only source is cold, failed, or due for proactive refresh."""
        scoped = frozenset(names)
        if not scoped or self._active_local_scope_covers(scoped) or self.closed or not self.available:
            return False
        now = time.monotonic()
        if self._last_local_attempt is not None and now - self._last_local_attempt < RETRY_SECONDS:
            return False
        for name in scoped:
            source = self.sources.get(name)
            if source is None or self.source_suppressed(name, now=now):
                continue
            if (
                self.source_probe_due(name, now=now)
                or source.updated is None
                or source.diagnostic is not None
                or (source.valid_until is not None and now >= source.valid_until)
                or now - source.updated >= max_age
            ):
                return True
        return False

    def ensure_local(
        self,
        operation: Callable[[int], Coroutine[Any, Any, None]],
        *,
        scope: frozenset[str],
    ) -> asyncio.Task[None] | None:
        """Run a single-flight local-only refresh independent of slow remote SSH crawls."""
        if self.closed or not self.available:
            return None
        if self._active_local_scope_covers(scope):
            return self._local_task
        self._last_local_attempt = time.monotonic()
        epoch = self.epoch
        previous = self._local_task if self._local_task is not None and not self._local_task.done() else None

        async def run_local() -> None:
            if previous is not None:
                try:
                    await asyncio.shield(previous)
                except Exception:
                    pass
            if self.current(epoch):
                await operation(epoch)

        task = asyncio.create_task(run_local(), name="worktree-local-refresh")
        self._local_task = task
        self._local_epoch = epoch
        self._local_scope = scope

        def finished(holder: asyncio.Task[None]) -> None:
            error = None if holder.cancelled() else holder.exception()
            if error is not None:
                log.error(
                    "Local worktree refresh failed",
                    exc_info=(type(error), error, error.__traceback__),
                )
            if self._local_task is holder:
                self._local_task = None

        task.add_done_callback(finished)
        return task

    def warm(
        self, operation: Callable[[int], Coroutine[Any, Any, None]],
        backfill: Callable[[], Coroutine[Any, Any, None]], wrappers: set[asyncio.Task[None]],
    ) -> asyncio.Task[None] | None:
        joined = self._active_scope_covers(None)
        task = self.ensure(operation)
        if task is not None and not joined and task is not self._warm_holder:
            self._warm_holder = task
            self._warm_callbacks.add(task)
            epoch = self.epoch

            def schedule(holder: asyncio.Task[None]) -> None:
                self._warm_callbacks.discard(holder)
                if (
                    not self.current(epoch) or holder.cancelled()
                    or holder.exception() is not None
                ):
                    return
                pending = asyncio.create_task(backfill(), name="worktree-classify-backfill")
                wrappers.add(pending)
                pending.add_done_callback(wrappers.discard)

            task.add_done_callback(schedule)
        return task

    def published(
        self, epoch: int, errors: dict[str, str | None],
        *, observed: dict[str, float] | None = None,
        valid_until: dict[str, float] | None = None,
    ) -> None:
        if not self.current(epoch):
            return
        self.generation += 1
        now = time.monotonic()
        for name, error in errors.items():
            source = self.sources[name]
            source.diagnostic = error
            if error is None:
                source.generation = self.generation
                source.updated = (observed or {}).get(name, now)
                source.valid_until = (valid_until or {}).get(name)
                source.last_success_at = utc_now()
        self.initialized = True

    def update_results(
        self, epoch: int, rows: dict[str, list[_Row]], names: list[str],
        results: list[list[_Row] | BaseException],
        *, read_order: dict[str, int] | None = None,
    ) -> dict[str, list[_Row]]:
        """Publish one completed source batch under its existing epoch."""
        if not self.current(epoch):
            return rows
        updated = dict(rows)
        errors: dict[str, str | None] = {}
        observations: dict[str, float] = {}
        windows: dict[str, float] = {}
        batch_had_error = False
        for name, result in zip(names, results, strict=True):
            if isinstance(result, BaseException) or getattr(result, "diagnostic", None) is not None:
                batch_had_error = True
            sequence = read_order.get(name) if read_order is not None else None
            previous = self._source_read_order.get(name)
            existing = self.sources.get(name)
            observed = getattr(result, "observed", None)
            if sequence is not None and previous is not None and sequence < previous:
                # A newer refresh (e.g. local-only) already observed this source;
                # never overwrite it with a buffered failure, degraded read, or stale rows.
                continue
            if isinstance(result, BaseException):
                # The buffered log renders exception objects as type placeholders.
                reason = (
                    str(result) if isinstance(result, DiscoveryReadError) else "source-read-failed"
                )
                if (
                    reason == "source-circuit-open"
                    and not self.source_suppressed(name)
                    and existing is not None
                    and existing.updated is not None
                    and existing.diagnostic is None
                ):
                    # A concurrent recovery probe succeeded and closed the circuit;
                    # do not replace recovered healthy evidence with an in-flight probe refusal.
                    continue
                log.warning(
                    "Worktree discovery failed for %s: %s (%s)",
                    name, reason, type(result).__name__,
                )
                errors[name] = reason
                # An admission refusal performed no read and must never advance
                # the read-start watermark ahead of an in-flight recovery probe.
                if sequence is not None and reason != "source-circuit-open":
                    self._source_read_order[name] = sequence
                continue
            diagnostic = getattr(result, "diagnostic", None)
            if diagnostic is not None:
                errors[name] = diagnostic
                if self.sources[name].updated is None and result:
                    updated[name] = result
                if sequence is not None:
                    self._source_read_order[name] = sequence
                continue
            if (
                sequence is None
                and observed is not None
                and existing is not None
                and existing.updated is not None
                and existing.diagnostic is None
                and observed < existing.updated
            ):
                continue
            updated[name] = result
            errors[name] = None
            if sequence is not None:
                self._source_read_order[name] = sequence
            if observed is not None:
                observations[name] = observed
            valid_until = getattr(result, "valid_until", None)
            if valid_until is not None:
                windows[name] = valid_until
        if batch_had_error:
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if current is not None and current in self._task_had_error:
                self._task_had_error[current] = True
        if errors or not names:
            self.published(epoch, errors, observed=observations, valid_until=windows)
        return updated

    async def wait(self, task: asyncio.Task[None] | None) -> dict[str, Any]:
        started = time.monotonic()
        epoch = self.epoch
        outcome = "unavailable"
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=LIVE_WAIT_SECONDS)
                outcome = (
                    "superseded" if epoch != self.epoch or self.closed
                    else self.last_outcome or "superseded"
                )
            except asyncio.TimeoutError:
                outcome = "failed" if task.done() else "timed-out"
            except Exception:
                # The holder callback logs the actual failure; this is wire evidence.
                outcome = "failed"
        return {
            "outcome": outcome,
            "wait_seconds": time.monotonic() - started,
            "wait_limit_seconds": LIVE_WAIT_SECONDS,
            "pending": self.pending,
        }

    async def close(self) -> None:
        self.closed = True
        self.epoch += 1
        if self.pending:
            # Observation expiry neither cancels nor releases the holder.
            await asyncio.wait({
                task for task in (self.task, self._live_task, self._local_task)
                if task is not None and not task.done()
            }, timeout=SHUTDOWN_WAIT_SECONDS)

    def source_deadline(
        self, name: str, generation: object, *, max_age: float = FRESH_SECONDS,
    ) -> float:
        """The original expiry of one published observation; never renewed."""
        source = self.sources.get(name)
        if (
            self.closed or source is None or source.updated is None
            or source.diagnostic is not None or source.generation != generation
        ):
            return time.monotonic()
        return source.valid_until if source.valid_until is not None else source.updated + max_age

    def metadata(
        self, *, max_age: float = FRESH_SECONDS, sampled_at: float | None = None,
    ) -> dict[str, Any]:
        now = time.monotonic() if sampled_at is None else sampled_at
        sources = {}
        for name, source in self.sources.items():
            age = None if source.updated is None else max(0.0, now - source.updated)
            budget = (
                source.valid_until - source.updated
                if source.valid_until is not None and source.updated is not None
                else max_age
            )
            sources[name] = {
                "generation": source.generation,
                **freshness_fields(
                    age=age, budget=budget, last_attempt=source.last_attempt_at,
                    last_success=source.last_success_at,
                    in_flight=not self.closed and source.in_flight_epoch == self.epoch
                    and source.in_flight_count > 0,
                    healthy=not self.closed and source.diagnostic is None,
                ),
                "freshness": (
                    "unknown" if age is None
                    else "stale" if source.diagnostic or self.closed or (
                        now >= source.valid_until if source.valid_until is not None
                        else age >= max_age
                    )
                    else "fresh"
                ),
                "completeness": (
                    "unknown" if age is None and source.diagnostic is None
                    else "incomplete" if source.diagnostic else "complete"
                ),
                "diagnostic": source.diagnostic,
            }
        complete = (
            self.available and self.initialized and not self.closed
            and all(s["completeness"] == "complete" for s in sources.values())
        )
        freshness = (
            "unavailable" if not self.available or self.closed
            else "unknown" if not self.initialized
            else "fresh" if complete and all(s["freshness"] == "fresh" for s in sources.values())
            else "stale"
        )
        return {
            "version": 1,
            "epoch": self.epoch,
            "generation": self.generation,
            "freshness": freshness,
            "completeness": (
                "complete" if complete else "incomplete" if self.initialized else "unknown"
            ),
            "refresh_pending": self.pending,
            "warming": self.pending and not self.initialized,
            "sources": sources,
            "last_refresh": {
                "outcome": self.last_outcome,
                "duration_seconds": self.last_duration,
                "explicit_refresh_wait_limit_seconds": LIVE_WAIT_SECONDS,
                "goal_seconds": LIVE_WAIT_SECONDS,
                "goal_met": (
                    None if self.pending or self.last_duration is None else
                    self.last_outcome == "complete" and self.last_duration <= LIVE_WAIT_SECONDS
                ),
            },
        }
