"""Strictly typed tests for protected and ambiguous SSH target lock eviction refusal."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
import ssh_manager.locks as locks_mod
from ssh_manager.locks import TargetBusyError, TargetLock


def _make(target: str, lock_dir: Path, *, op: str = "remote-cmd") -> TargetLock:
    return TargetLock(target, op=op, directory=lock_dir)


@pytest.mark.parametrize(
    ("payload", "expected_reason"),
    [
        ({"pid": 424242, "op": "session-host", "target": "cs-prot", "started_at": 100.0}, "protected"),
        ({"pid": "424242", "op": "session-host", "target": "cs-prot", "started_at": 100.0, "protected": True}, "protected"),
        ({"pid": 424242.0, "op": "session-host", "target": "cs-prot", "started_at": 100.0, "protected": True}, "protected"),
        ({"pid": 424242, "op": "session-host", "target": "cs-prot", "started_at": "bad-ts"}, "protected"),
        ({"pid": 424242, "op": "stdio", "target": "cs-prot", "started_at": 100.0, "protected": True}, "protected"),
        ({"pid": 424242, "target": "cs-prot", "started_at": 100.0}, "ambiguous"),
        ({"pid": 424242, "op": "", "target": "cs-prot", "started_at": 100.0}, "ambiguous"),
        ({"pid": 424242, "op": None, "target": "cs-prot", "started_at": 100.0}, "ambiguous"),
        ({"pid": 424242, "op": "unknown", "target": "cs-prot", "started_at": 100.0}, "ambiguous"),
        ({"pid": 424242, "op": "shared-daemon", "target": "cs-prot", "started_at": 100.0}, "ambiguous"),
        ({"pid": 424242, "op": "stdio", "target": "cs-prot", "started_at": 100.0, "protected": "yes"}, "ambiguous"),
    ],
)
def test_force_refuses_protected_or_ambiguous_holders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
    expected_reason: str,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("cs-prot", lock_dir)
    raw = json.dumps(payload)
    lock.path.write_text(raw, encoding="utf-8")
    terminated: list[int] = []
    monkeypatch.setattr(locks_mod, "pid_alive", lambda pid: pid == 424242)
    monkeypatch.setattr(locks_mod, "_terminate", lambda pid, **_kw: terminated.append(pid))

    with pytest.raises(TargetBusyError) as exc_info:
        lock.acquire(force=True)

    assert terminated == []
    assert lock.path.read_text(encoding="utf-8") == raw
    assert exc_info.value.force_refused is True
    assert exc_info.value.refusal_reason == expected_reason
    message = exc_info.value.user_message()
    assert "Refusing to evict" in message
    assert "re-run with --force" not in message


def test_numeric_string_pid_protected_holder_is_preserved_without_force(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("cs-str-pid", lock_dir)
    raw = json.dumps({
        "pid": "424242",
        "op": "session-host",
        "target": "cs-str-pid",
        "started_at": 100.0,
        "protected": True,
    })
    lock.path.write_text(raw, encoding="utf-8")
    monkeypatch.setattr(locks_mod, "pid_alive", lambda pid: pid == 424242)

    with pytest.raises(TargetBusyError) as exc_info:
        lock.acquire(force=False)

    assert exc_info.value.holder.pid == 424242
    assert exc_info.value.refusal_reason == "protected"
    assert lock.path.read_text(encoding="utf-8") == raw


def test_stale_protected_session_host_is_reclaimed_when_dead(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("cs-dead-host", lock_dir)
    lock.path.write_text(
        json.dumps({"pid": 424242, "op": "session-host", "target": "cs-dead-host", "started_at": 100.0}),
        encoding="utf-8",
    )
    terminated: list[int] = []
    monkeypatch.setattr(locks_mod, "pid_alive", lambda _pid: False)
    monkeypatch.setattr(locks_mod, "_terminate", lambda pid, **_kw: terminated.append(pid))

    lock.acquire(force=True)
    try:
        assert terminated == []
        holder = lock.read_holder()
        assert holder is not None and holder.pid == os.getpid() and holder.op == "remote-cmd"
    finally:
        lock.release()


def test_force_allows_legacy_exec_holder_eviction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("container:demo", lock_dir, op="exec")
    lock.path.write_text(
        json.dumps({"pid": 424242, "op": "exec", "target": "container:demo", "started_at": 100.0}),
        encoding="utf-8",
    )
    terminated: list[int] = []
    monkeypatch.setattr(locks_mod, "pid_alive", lambda pid: pid == 424242 and not terminated)
    monkeypatch.setattr(locks_mod, "_terminate", lambda pid, **_kw: terminated.append(pid))

    lock.acquire(force=True)
    try:
        assert terminated == [424242]
        holder = lock.read_holder()
        assert holder is not None and holder.pid == os.getpid()
    finally:
        lock.release()


def test_force_does_not_unlink_protected_replacement_arriving_during_eviction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("cs-race", lock_dir)
    lock.path.write_text(
        json.dumps({"pid": 411111, "op": "stdio", "target": "cs-race", "started_at": 100.0}),
        encoding="utf-8",
    )
    replacement = json.dumps({
        "pid": 422222,
        "op": "session-host",
        "target": "cs-race",
        "started_at": 200.0,
        "protected": True,
    })
    terminated: list[int] = []

    def swap_during_terminate(pid: int, **_kw: Any) -> None:
        terminated.append(pid)
        lock.path.unlink()
        lock.path.write_text(replacement, encoding="utf-8")

    monkeypatch.setattr(locks_mod, "pid_alive", lambda pid: pid in (411111, 422222))
    monkeypatch.setattr(locks_mod, "_terminate", swap_during_terminate)

    with pytest.raises(TargetBusyError) as exc_info:
        lock.acquire(force=True)

    assert terminated == [411111]
    assert exc_info.value.holder.pid == 422222
    assert exc_info.value.force_refused is True
    assert lock.path.read_text(encoding="utf-8") == replacement


def test_guard_serializes_stale_validation_against_protected_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("cs-stale-race", lock_dir)
    lock.path.write_text(
        json.dumps({"pid": 411111, "op": "stdio", "target": "cs-stale-race", "started_at": 100.0}),
        encoding="utf-8",
    )
    replacement = json.dumps({
        "pid": 422222,
        "op": "session-host",
        "target": "cs-stale-race",
        "started_at": 200.0,
        "protected": True,
    })
    swapped = False

    def alive_with_race(pid: int) -> bool:
        nonlocal swapped
        if pid == 411111 and not swapped:
            swapped = True
            lock.path.unlink()
            lock.path.write_text(replacement, encoding="utf-8")
            return False
        return pid == 422222

    monkeypatch.setattr(locks_mod, "pid_alive", alive_with_race)

    with pytest.raises(TargetBusyError) as exc_info:
        lock.acquire(force=True)

    assert exc_info.value.holder.pid == 422222
    assert exc_info.value.force_refused is True
    assert lock.path.read_text(encoding="utf-8") == replacement


def test_session_host_acquire_writes_protected_flag(tmp_path: Path) -> None:
    lock_dir = tmp_path / "locks"
    lock = _make("cs-bridge", lock_dir, op="session-host")
    lock.acquire()
    try:
        data = json.loads(lock.path.read_text(encoding="utf-8"))
        assert data["op"] == "session-host"
        assert data["protected"] is True
    finally:
        lock.release()


@pytest.mark.parametrize("pid_value", ["424242", "+424242", 424242.0])
def test_integral_numeric_and_string_pids_preserved_without_force(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pid_value: Any,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("cs-num-pid", lock_dir)
    raw = json.dumps({
        "pid": pid_value,
        "op": "session-host",
        "target": "cs-num-pid",
        "started_at": 100.0,
        "protected": True,
    })
    lock.path.write_text(raw, encoding="utf-8")
    monkeypatch.setattr(locks_mod, "pid_alive", lambda pid: pid == 424242)

    with pytest.raises(TargetBusyError) as exc_info:
        lock.acquire(force=False)

    assert exc_info.value.holder.pid == 424242
    assert lock.path.read_text(encoding="utf-8") == raw


@pytest.mark.parametrize(
    "payload",
    [
        {"pid": True, "op": "session-host", "protected": True},
        {"op": "session-host", "protected": True},
        {"pid": "²", "op": "session-host", "protected": True},
        {"pid": -424242, "op": "session-host", "protected": True},
    ],
)
@pytest.mark.parametrize("force", [False, True])
def test_invalid_or_missing_pid_protected_lock_is_not_deleted(
    tmp_path: Path,
    payload: dict[str, Any],
    force: bool,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("cs-bad-pid", lock_dir)
    raw = json.dumps(payload)
    lock.path.write_text(raw, encoding="utf-8")

    with pytest.raises(TargetBusyError) as exc_info:
        lock.acquire(force=force)

    assert exc_info.value.holder.pid == -1
    assert exc_info.value.refusal_reason == "protected"
    assert lock.path.read_text(encoding="utf-8") == raw


@pytest.mark.parametrize("raw", ["", "   ", '{"pid": 424242, "op": "session-ho'])
@pytest.mark.parametrize("force", [False, True])
def test_paused_legacy_incomplete_reservation_is_not_deleted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
    force: bool,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("cs-legacy-incomplete", lock_dir)
    lock.path.write_text(raw, encoding="utf-8")
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    with pytest.raises(TargetBusyError) as exc_info:
        lock.acquire(force=force)

    assert exc_info.value.refusal_reason == "ambiguous"
    assert lock.path.exists() and lock.path.read_text(encoding="utf-8") == raw


def test_release_propagates_read_permission_error_and_retains_pending_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_dir = tmp_path / "locks"
    lock = _make("cs-read-err", lock_dir, op="session-host")
    lock.acquire()
    assert lock.path.exists()
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    orig_read_text = Path.read_text
    deny = True

    def flaky_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == lock.path and deny:
            raise PermissionError("temporary sharing violation")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    # read_holder() preserves unreadable-state behavior (returns None).
    assert lock.read_holder() is None

    # release() must NOT treat PermissionError as absence: it retries, retains _held
    # and pending cleanup, leaves the file untouched, and raises PermissionError.
    with pytest.raises(PermissionError, match="temporary sharing violation"):
        lock.release()
    assert lock._held is True
    assert lock.path.exists()
    assert lock.path in locks_mod._PENDING_RELEASES

    # Once the transient read error clears, an unrelated lock operation drains cleanup.
    deny = False
    other = _make("cs-read-err-other", lock_dir, op="remote-cmd")
    other.acquire()
    try:
        assert not lock.path.exists()
        assert lock._held is False
        assert lock.path not in locks_mod._PENDING_RELEASES
    finally:
        other.release()


def test_unrelated_target_drain_backs_off_and_bounds_inline_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    lock_dir = tmp_path / "locks"
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    contended = _make("cs-contended-backoff", lock_dir, op="session-host")
    contended.acquire()
    probe_count = 0
    seen_timeouts: list[float] = []

    @contextmanager
    def always_contended(*, timeout: float = 5.0) -> Any:
        nonlocal probe_count
        probe_count += 1
        seen_timeouts.append(timeout)
        raise OSError("persistently contended guard")
        yield  # pragma: no cover

    monkeypatch.setattr(contended, "_mutation_guard", always_contended)
    with pytest.raises(OSError, match="persistently contended guard"):
        contended.release()

    # 1. Within the 0.25s backoff window, 5 unrelated acquire/release cycles (10 drain
    # triggers) probe the persistently contended target only once with timeout=0.0.
    probe_count = 0
    seen_timeouts.clear()
    for i in range(5):
        other = _make(f"cs-workcount-{i}", lock_dir, op="remote-cmd")
        other.acquire()
        other.release()

    assert probe_count == 1
    assert seen_timeouts == [0.0]

    # 2. Backoff doubles on repeated failure: ready at +0.25s, skipped at +0.60s, ready at +0.75s.
    clock[0] = 100.25
    locks_mod.drain_pending_releases()
    assert probe_count == 2
    clock[0] = 100.60
    locks_mod.drain_pending_releases()
    assert probe_count == 2
    clock[0] = 100.75
    locks_mod.drain_pending_releases()
    assert probe_count == 3

    # 3. Aggregate inline budget stops draining remaining entries once exhausted.
    contended2 = _make("cs-contended-budget", lock_dir, op="session-host")
    contended2.acquire()
    probes2 = 0

    @contextmanager
    def slow_contended(*, timeout: float = 5.0) -> Any:
        nonlocal probes2
        probes2 += 1
        clock[0] += 0.10
        raise OSError("slow contended guard")
        yield  # pragma: no cover

    monkeypatch.setattr(contended2, "_mutation_guard", slow_contended)
    with pytest.raises(OSError, match="slow contended guard"):
        contended2.release()

    probes2 = 0
    probe_count = 0
    # Make both pending entries ready simultaneously; first entry exhausts the 0.05s budget.
    clock[0] = 200.0
    monkeypatch.setattr(contended, "_mutation_guard", slow_contended)
    locks_mod.drain_pending_releases(max_inline_budget=0.05)
    assert probes2 == 1

    # Cleanup pending registry and lock files so later tests remain isolated.
    with locks_mod._PENDING_LOCK:
        locks_mod._PENDING_RELEASES.pop(contended.path, None)
        locks_mod._PENDING_RELEASES.pop(contended2.path, None)
    contended.path.unlink(missing_ok=True)
    contended2.path.unlink(missing_ok=True)


def test_resumed_drain_preserves_ownership_after_same_instance_reacquire(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    import threading

    lock_dir = tmp_path / "locks"
    lock = _make("cs-same-instance-reacq", lock_dir, op="session-host")
    lock.acquire()
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    orig_guard = lock._mutation_guard
    fail_first_release = True
    drain_paused = threading.Event()
    resume_drain = threading.Event()
    drain_tid: list[int] = []

    @contextmanager
    def coordinated_guard(*, timeout: float = 5.0) -> Any:
        if fail_first_release:
            raise OSError("temporary guard contention")
        if drain_tid and threading.get_ident() == drain_tid[0]:
            drain_paused.set()
            assert resume_drain.wait(timeout=5.0)
        with orig_guard(timeout=timeout):
            yield

    monkeypatch.setattr(lock, "_mutation_guard", coordinated_guard)
    with pytest.raises(OSError, match="temporary guard contention"):
        lock.release()
    assert lock.path in locks_mod._PENDING_RELEASES

    fail_first_release = False
    errors: list[BaseException] = []

    def run_drain() -> None:
        drain_tid.append(threading.get_ident())
        try:
            locks_mod.drain_pending_releases(guard_timeout=2.0, max_inline_budget=2.0)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    worker = threading.Thread(target=run_drain)
    worker.start()
    assert drain_paused.wait(timeout=5.0)

    # While drain is paused right before taking the guard, remove the old file and
    # reacquire the exact same TargetLock instance (clearing the pending entry).
    lock.path.unlink()
    lock.acquire()
    assert lock._held is True
    assert lock.path.exists()
    assert lock.path not in locks_mod._PENDING_RELEASES

    # Resume the stale drain: it must neither unlink the fresh lock nor clear _held.
    resume_drain.set()
    worker.join(timeout=5.0)
    assert errors == []
    assert lock.path.exists()
    assert lock._held is True

    # Subsequent release() on the same instance cleanly removes the live-PID lock.
    lock.release()
    assert not lock.path.exists()
    assert lock._held is False


def test_stale_normal_release_does_not_delete_fresh_same_instance_reacquire(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    import threading

    lock_dir = tmp_path / "locks"
    lock = _make("cs-stale-normal-rel", lock_dir, op="session-host")
    lock.acquire()
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    orig_guard = lock._mutation_guard
    release_paused = threading.Event()
    resume_release = threading.Event()
    release_tid: list[int] = []

    @contextmanager
    def pause_old_release(*, timeout: float = 5.0) -> Any:
        if release_tid and threading.get_ident() == release_tid[0]:
            release_paused.set()
            assert resume_release.wait(timeout=5.0)
        with orig_guard(timeout=timeout):
            yield

    monkeypatch.setattr(lock, "_mutation_guard", pause_old_release)
    errors: list[BaseException] = []

    def run_stale_release() -> None:
        release_tid.append(threading.get_ident())
        try:
            lock.release()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    worker = threading.Thread(target=run_stale_release)
    worker.start()
    assert release_paused.wait(timeout=5.0)

    # While old release() is paused before entering the guard, replace and reacquire
    # the exact same TargetLock instance (updating _owned_stat and generation).
    lock.path.unlink()
    lock.acquire()
    assert lock.path.exists()
    assert lock._held is True

    # Resuming the stale release must neither delete the fresh lock nor clear _held.
    resume_release.set()
    worker.join(timeout=5.0)
    assert errors == []
    assert lock.path.exists()
    assert lock._held is True

    # Fresh release still cleanly removes the live-PID lock.
    lock.release()
    assert not lock.path.exists()
    assert lock._held is False


def test_failed_release_does_not_register_pending_after_other_instance_adopts_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    lock_dir = tmp_path / "locks"
    first = _make("cs-adopt-pending", lock_dir, op="session-host")
    first.acquire()
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    second = _make("cs-adopt-pending", lock_dir, op="session-host")
    adopted = False

    @contextmanager
    def fail_then_adopt(*, timeout: float = 5.0) -> Any:
        nonlocal adopted
        if not adopted:
            adopted = True
            # Another TargetLock instance adopts the same-PID lock while first.release() fails.
            second.acquire()
        raise OSError("temporary guard failure")
        yield  # pragma: no cover

    monkeypatch.setattr(first, "_mutation_guard", fail_then_adopt)
    first.release()

    # Adoption superseded first's generation: no pending cleanup may be registered for second's lock,
    # and an unrelated drain must leave second's lock intact.
    assert first.path not in locks_mod._PENDING_RELEASES
    assert second.path.exists()
    assert second._held is True
    locks_mod.drain_pending_releases(guard_timeout=0.0)
    assert second.path.exists()

    # Second's own release cleanly removes the lock.
    second.release()
    assert not second.path.exists()


def test_aliased_directory_adoption_prevents_stale_drain_deletion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    lock_dir = tmp_path / "locks"
    aliased_dir = lock_dir / ".." / "locks"
    first = _make("cs-alias-adopt", lock_dir, op="session-host")
    first.acquire()
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    orig_guard = first._mutation_guard
    fail_guard = True

    @contextmanager
    def flaky_guard(*, timeout: float = 5.0) -> Any:
        if fail_guard:
            raise OSError("temporary guard failure")
        with orig_guard(timeout=timeout):
            yield

    monkeypatch.setattr(first, "_mutation_guard", flaky_guard)
    with pytest.raises(OSError, match="temporary guard failure"):
        first.release()
    assert first.path in locks_mod._PENDING_RELEASES

    # Another instance using an aliased path adopts the same-PID lock; both share
    # the canonical path/generation key, so pending cleanup is cleared and a later
    # drain cannot delete the active lock.
    fail_guard = False
    adopted = _make("cs-alias-adopt", aliased_dir, op="session-host")
    assert adopted.path == first.path
    adopted.acquire()
    assert first.path not in locks_mod._PENDING_RELEASES
    locks_mod.drain_pending_releases(guard_timeout=0.0)
    assert adopted.path.exists()
    assert adopted._held is True

    adopted.release()
    assert not adopted.path.exists()


def test_normal_release_contention_uses_nonblocking_guard_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    lock_dir = tmp_path / "locks"
    lock = _make("cs-release-nonblocking", lock_dir, op="session-host")
    lock.acquire()
    seen_timeouts: list[float] = []
    orig_guard = lock._mutation_guard

    @contextmanager
    def record_guard(*, timeout: float = 5.0) -> Any:
        seen_timeouts.append(timeout)
        with orig_guard(timeout=timeout):
            yield

    monkeypatch.setattr(lock, "_mutation_guard", record_guard)
    contender = _make("cs-release-nonblocking", lock_dir, op="remote-cmd")
    started = time.monotonic()
    with contender._mutation_guard(timeout=2.0):
        with pytest.raises(OSError):
            lock.release()
    elapsed = time.monotonic() - started

    assert seen_timeouts == [0.0, 0.0, 0.0]
    assert elapsed < 1.0
    assert lock.path.exists()
    assert lock._held is True
    assert lock.path in locks_mod._PENDING_RELEASES

    locks_mod.drain_pending_releases(guard_timeout=0.0)
    assert not lock.path.exists()
    assert lock._held is False
    assert lock.path not in locks_mod._PENDING_RELEASES


def test_release_retries_under_guard_and_never_deletes_unguarded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    lock_dir = tmp_path / "locks"
    lock = _make("cs-release-retry", lock_dir, op="session-host")
    lock.acquire()
    assert lock.path.exists()
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    # 1. Transient guard failure retries under the guard and completes cleanly.
    original_guard = lock._mutation_guard
    calls = 0

    @contextmanager
    def transient_guard(*, timeout: float = 5.0) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("temporary guard contention")
        with original_guard(timeout=timeout):
            yield

    monkeypatch.setattr(lock, "_mutation_guard", transient_guard)
    lock.release()
    assert calls == 2
    assert not lock.path.exists()

    # 2. Transient unlink failure retries inside release() until unlinked.
    lock_u = _make("cs-release-unlink-retry", lock_dir, op="session-host")
    lock_u.acquire()
    orig_unlink = lock_u._force_unlink
    unlink_attempts = 0

    def flaky_unlink() -> None:
        nonlocal unlink_attempts
        unlink_attempts += 1
        if unlink_attempts == 1:
            return
        orig_unlink()

    monkeypatch.setattr(lock_u, "_force_unlink", flaky_unlink)
    lock_u.release()
    assert unlink_attempts == 2
    assert not lock_u.path.exists()

    # 3. Persistent guard failure retains deferred cleanup and drains on next lock operation.
    lock2 = _make("cs-release-persistent", lock_dir, op="session-host")
    lock2.acquire()
    guard_ok = False
    orig_guard2 = lock2._mutation_guard

    @contextmanager
    def toggle_guard(*, timeout: float = 5.0) -> Any:
        if not guard_ok:
            raise OSError("guard unavailable")
        with orig_guard2(timeout=timeout):
            yield

    monkeypatch.setattr(lock2, "_mutation_guard", toggle_guard)
    with pytest.raises(OSError, match="guard unavailable"):
        lock2.release()
    assert lock2.path.exists()
    guard_ok = True
    # Even if the caller dropped lock2, another lock's acquire() drains the pending release.
    other = _make("cs-other-target", lock_dir, op="remote-cmd")
    other.acquire()
    try:
        assert not lock2.path.exists()
    finally:
        other.release()


def test_delayed_drain_cannot_delete_newly_acquired_lock_and_is_nonblocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    lock_dir = tmp_path / "locks"
    old_lock = _make("cs-reacq", lock_dir, op="session-host")
    old_lock.acquire()
    seen_timeouts: list[float] = []

    @contextmanager
    def fail_guard(*, timeout: float = 5.0) -> Any:
        seen_timeouts.append(timeout)
        raise OSError("contended guard")
        yield  # pragma: no cover

    monkeypatch.setattr(old_lock, "_mutation_guard", fail_guard)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    with pytest.raises(OSError, match="contended guard"):
        old_lock.release()

    # Non-blocking drain on unrelated acquire uses timeout=0.0 and single attempt (no stall).
    seen_timeouts.clear()
    unrelated = _make("cs-unrelated", lock_dir, op="remote-cmd")
    unrelated.acquire()
    try:
        assert seen_timeouts == [0.0]
    finally:
        unrelated.release()

    # Replace old_lock with a fresh re-acquisition in the same process; delayed drain must not unlink it.
    old_lock.path.unlink()
    fresh_lock = _make("cs-reacq", lock_dir, op="session-host")
    fresh_lock.acquire()
    try:
        monkeypatch.setattr(old_lock, "_mutation_guard", old_lock.__class__._mutation_guard.__get__(old_lock, TargetLock))
        old_lock.release(_draining=True)
        assert fresh_lock.path.exists()
        holder = fresh_lock.read_holder()
        assert holder is not None and holder.pid == os.getpid()
    finally:
        fresh_lock.release()


def test_first_time_guard_initialization_serializes_concurrent_contenders(tmp_path: Path) -> None:
    import threading

    lock_dir = tmp_path / "locks"
    first = _make("cs-first-guard", lock_dir)
    second = _make("cs-first-guard", lock_dir)
    entered = threading.Event()
    release_first = threading.Event()
    second_acquired = threading.Event()
    errors: list[BaseException] = []

    def hold_guard() -> None:
        try:
            with first._mutation_guard(timeout=2.0):
                entered.set()
                release_first.wait(timeout=2.0)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def contend_guard() -> None:
        try:
            assert entered.wait(timeout=2.0)
            with second._mutation_guard(timeout=2.0):
                second_acquired.set()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=hold_guard)
    t2 = threading.Thread(target=contend_guard)
    t1.start()
    t2.start()
    assert entered.wait(timeout=2.0)
    assert not second_acquired.wait(timeout=0.05)
    release_first.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert errors == []
    assert second_acquired.is_set()
