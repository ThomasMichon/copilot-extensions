"""Installed member concurrency keeps original failures and finite settlement."""
from __future__ import annotations

from collections.abc import Callable, Iterable
import concurrent.futures
from pathlib import Path
import sys
import threading
from types import TracebackType
from typing import Any, cast

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libs" / "versioned-runtime"))

from test_installer_closed_wheels import engine as engine  # noqa: PLC0414
from installer_engine_health import _ORDERED_WHEEL_MEMBER_CHECK


def verify(rows: Iterable[object], check: Callable[[object], None]) -> None:
    namespace: dict[str, Any] = {}
    exec(_ORDERED_WHEEL_MEMBER_CHECK, namespace)
    run = cast(
        "Callable[[Iterable[object], Callable[[object], None]], None]",
        namespace["_verify_wheel_members"],
    )
    run(rows, check)


def test_member_reads_overlap_with_four_entry_lookahead_and_join() -> None:
    produced: list[int] = []
    completed: list[int] = []
    initial: list[int] = []
    fourth = threading.Event()
    lock = threading.Lock()
    active = 0
    peak = 0

    def rows() -> Iterable[object]:
        for number in range(9):
            produced.append(number)
            yield number

    def check(value: object) -> None:
        nonlocal active, peak
        number = cast("int", value)
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            if number == 0:
                assert fourth.wait(3)
                initial.append(len(produced))
            elif number == 3:
                fourth.set()
            with lock:
                completed.append(number)
        finally:
            with lock:
                active -= 1

    verify(rows(), check)
    assert initial == [4]
    assert sorted(completed) == list(range(9))
    assert 2 <= peak <= 4
    assert active == 0


@pytest.mark.parametrize("later_iterator_failure", [False, True])
def test_earlier_member_failure_wins_and_started_checks_settle(later_iterator_failure: bool) -> None:
    later = threading.Event()
    completed: set[object] = set()
    error = ValueError("earlier installed member")

    def rows() -> Iterable[object]:
        yield 0
        yield 1
        if later_iterator_failure:
            raise LookupError("later RECORD iteration")

    def check(value: object) -> None:
        try:
            if value == 0:
                assert later.wait(3)
                raise error
            later.set()
            raise RuntimeError("later installed member")
        finally:
            completed.add(value)

    with pytest.raises(ValueError) as failure:
        verify(rows(), check)
    assert failure.value is error
    assert completed == {0, 1}


def test_record_iteration_failure_waits_for_earlier_members() -> None:
    completed: list[object] = []
    error = LookupError("malformed RECORD iteration")

    def rows() -> Iterable[object]:
        yield 0
        raise error

    with pytest.raises(LookupError) as failure:
        verify(rows(), completed.append)
    assert failure.value is error
    assert completed == [0]


@pytest.mark.parametrize("earlier_failure", [False, True])
def test_submission_failure_preserves_priority_and_joins_started_work(
    monkeypatch: pytest.MonkeyPatch, earlier_failure: bool,
) -> None:
    original = concurrent.futures.ThreadPoolExecutor
    released = threading.Event()
    completed: list[object] = []
    earlier = ValueError("earlier member failure")
    submission = OSError("later executor submission")

    class FailingExecutor:
        def __init__(self, *, max_workers: int) -> None:
            self.pool = original(max_workers=max_workers)
            self.calls = 0

        def __enter__(self) -> FailingExecutor:
            return self

        def __exit__(
            self, exc_type: type[BaseException] | None, exc: BaseException | None,
            traceback: TracebackType | None,
        ) -> None:
            self.pool.shutdown(wait=True)

        def submit(
            self, check: Callable[[object], None], row: object,
        ) -> concurrent.futures.Future[None]:
            self.calls += 1
            if self.calls == 2:
                released.set()
                raise submission
            return self.pool.submit(check, row)

    def check(value: object) -> None:
        try:
            assert released.wait(3)
            if earlier_failure:
                raise earlier
        finally:
            completed.append(value)

    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", FailingExecutor)
    expected = ValueError if earlier_failure else OSError
    with pytest.raises(expected) as failure:
        verify(range(8), check)
    assert failure.value is (earlier if earlier_failure else submission)
    assert completed == [0]


def test_verify_application_wheels_parallelizes_multi_wheel_verification_and_rejects_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import time
    from types import SimpleNamespace

    import installer_engine_health as health

    wheels_dir = tmp_path / "wheels"
    wheels_dir.mkdir()
    dists: list[tuple[str, str, str, str]] = []
    for idx in range(3):
        fn = f"pkg_{idx}-1.0.0-py3-none-any.whl"
        body = f"wheel-bytes-{idx}".encode("ascii")
        (wheels_dir / fn).write_bytes(body)
        dists.append((f"pkg-{idx}", "1.0.0", fn, "sha256:" + hashlib.sha256(body).hexdigest()))

    wheel_inputs = SimpleNamespace(distributions=tuple(dists), deadline=time.monotonic() + 30.0)
    barrier = threading.Barrier(3, timeout=5.0)
    real_open = cast("Callable[[Path], Any]", getattr(health, "_open"))

    def _sync_open(path: Path) -> Any:
        barrier.wait()
        return real_open(path)

    monkeypatch.setattr(health, "_open", _sync_open)
    health.verify_application_wheels(cast("Any", wheel_inputs), tmp_path)

    monkeypatch.setattr(health, "_open", real_open)
    (wheels_dir / "pkg_1-1.0.0-py3-none-any.whl").write_bytes(b"tampered-bytes")
    with pytest.raises(health.HealthRepairRequired, match="differs from its retained"):
        health.verify_application_wheels(cast("Any", wheel_inputs), tmp_path)
