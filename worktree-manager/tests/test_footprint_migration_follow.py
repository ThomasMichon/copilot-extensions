"""footprint migrate publishes the follow record and fences writers around its copy window."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from _footprint_migration_fixtures import (
    FakeSteps,
    isolate_home,
    journal,
    legacy_profile,
    run,
    selector,
)

from worktree_manager import footprint_follow as follow
from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_processes as processes
from worktree_manager import footprint_migration_state as states


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("WSL_DISTRO_NAME", "Synthetic-Footprint-Test")
    return isolate_home(tmp_path, monkeypatch)


_LEGACY = Path(".agent-dispatch") / "tasks.sqlite3"
_NEW = Path(".copilot-extensions") / "apps" / "agent-dispatch" / "tasks.sqlite3"


def _resolved(home: Path) -> tuple[Path, Path]:
    """Where a writer pinned to each side's dispatch database writes now."""
    return follow.follow_root(home / _LEGACY, home), follow.follow_root(home / _NEW, home)


def _follows_selected_side(home: Path) -> bool:
    selected = home / (_NEW if migration.read_selector(home) == "new" else _LEGACY)
    return _resolved(home) == (selected, selected)


class _Killed(BaseException):
    """The migration process dies here; no `except Exception` handler runs."""


def test_apply_fences_the_copy_window_then_publishes_the_record(home: Path) -> None:
    legacy_profile(home)
    fenced: list[bool] = []
    seen: dict[str, object] = {}

    def enumerate_processes() -> list[processes.ProcessInfo]:
        fenced.append(follow.fence_active(home))
        if fenced[-1]:
            # The migration's own lifecycle verbs pass its fence.
            seen.setdefault("owner", os.environ.get(follow.FENCE_OWNER_ENV))
        return []

    def during_switch() -> None:
        # Services start after the record and selector are published, still fenced.
        seen["switch"] = follow.fence_active(home)
        record = follow.read_selected(home)
        seen["record"] = None if record is None else record["selector"]

    steps = FakeSteps(home, on_switch=during_switch)
    result = run(migration.apply, home, steps, enumerator=enumerate_processes)

    assert result["outcome"] == "applied", result
    # The plan's census runs unfenced; the drain after quiesce runs fenced.
    assert fenced[0] is False and fenced[-1] is True, fenced
    assert seen == {"owner": result["migrationId"], "switch": True, "record": "new"}
    assert follow.FENCE_OWNER_ENV not in os.environ
    assert not (follow.folder(home) / "fence").exists()
    record = follow.read_selected(home)
    assert selector(home) == "new\n"
    assert record is not None and record["migrationId"] == result["migrationId"]
    assert not (follow.folder(home) / "follow").exists()
    assert _resolved(home) == (home / _NEW, home / _NEW)
    legacy = home / ".agent-dispatch"
    assert follow.follow_root(legacy / "versions" / "0.1.0", home) == legacy / "versions" / "0.1.0"
    assert "follow" not in journal(result) and "followError" not in journal(result)


def test_rollback_republishes_the_record_for_the_legacy_side(home: Path) -> None:
    legacy_profile(home)
    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied

    result = run(migration.rollback, home, FakeSteps(home))

    assert result["outcome"] == "rolled-back", result
    record = follow.read_selected(home)
    assert selector(home) == "legacy\n"
    assert record is not None and record["direction"] == "new-to-legacy"
    assert record["migrationId"] == result["migrationId"]
    assert _resolved(home) == (home / _LEGACY, home / _LEGACY)
    assert not (follow.folder(home) / "fence").exists()


@pytest.mark.parametrize("action", ["apply", "rollback"])
def test_every_selector_a_reader_can_observe_already_has_its_record(
    home: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    legacy_profile(home)
    if action == "rollback":
        assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    real = migration.write_selector
    observed: list[tuple[str, bool, bool]] = []

    def write_selector(target: Path, value: str) -> None:
        # Just before and just after the commit, as a crash there would leave it.
        observed.append((migration.read_selector(target), follow.fence_active(target),
                         _follows_selected_side(target)))
        real(target, value)
        observed.append((migration.read_selector(target), follow.fence_active(target),
                         _follows_selected_side(target)))

    monkeypatch.setattr(migration, "write_selector", write_selector)
    result = run(getattr(migration, action), home, FakeSteps(home))

    assert result["outcome"] in ("applied", "rolled-back"), result
    before, after = ("legacy", "new") if action == "apply" else ("new", "legacy")
    assert observed == [(before, True, True), (after, True, True)]


@pytest.mark.parametrize("action", ["apply", "rollback"])
@pytest.mark.parametrize("committed", [False, True])
def test_a_migration_killed_at_the_selector_commit_leaves_live_writers_on_one_side(
    home: Path, monkeypatch: pytest.MonkeyPatch, action: str, committed: bool,
) -> None:
    legacy_profile(home)
    if action == "rollback":
        assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    real = migration.write_selector

    def write_selector(target: Path, value: str) -> None:
        if committed:
            real(target, value)
        raise _Killed

    monkeypatch.setattr(migration, "write_selector", write_selector)
    with pytest.raises(_Killed):
        run(getattr(migration, action), home, FakeSteps(home))

    before, after = ("legacy", "new") if action == "apply" else ("new", "legacy")
    assert migration.read_selector(home) == (after if committed else before)
    assert _follows_selected_side(home)


def test_the_fence_holds_through_switch_verify_and_compensation(home: Path) -> None:
    legacy_profile(home)
    fenced: dict[str, bool] = {}

    class Watching(FakeSteps):
        def switch(self, context: migration.Context) -> dict[str, Any]:
            fenced["switch"] = follow.fence_active(home)
            return super().switch(context)

        def verify(self, context: migration.Context) -> list[dict[str, Any]]:
            fenced["verify"] = follow.fence_active(home)
            return super().verify(context)

        def unswitch(self, context: migration.Context) -> dict[str, Any]:
            fenced["unswitch"] = follow.fence_active(home)
            return super().unswitch(context)

        def restored(self, context: migration.Context) -> dict[str, Any]:
            fenced["restored"] = follow.fence_active(home)
            return super().restored(context)

    result = run(migration.apply, home, Watching(home, problems=({"reason": "x"},)))

    assert result["outcome"] == "failed", result
    assert fenced == {"switch": True, "verify": True, "unswitch": True, "restored": True}
    assert not follow.fence_active(home)


def test_a_switch_slower_than_the_fence_window_stays_fenced_through_compensation(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    clock = _fake_clock(monkeypatch)
    monkeypatch.setattr(migration, "_FENCE_RENEW_SECONDS", 0.01)
    fenced: dict[str, bool] = {}

    def elapse(seconds: float, step: float = 30.0) -> None:
        # Activation runs for `seconds`; each step waits for a heartbeat to land.
        for done in range(int(seconds // step)):
            clock[0] += step
            deadline = time.monotonic() + 5
            while (fence := follow.read_fence(home)) and fence["expiresAt"] <= clock[0] + step:
                if time.monotonic() >= deadline:  # nothing renews it: let the rest pass
                    clock[0] += seconds - (done + 1) * step
                    return
                time.sleep(0.005)

    class Slow(FakeSteps):
        def switch(self, context: migration.Context) -> dict[str, Any]:
            # Longer than the whole window the last pre-switch renewal granted.
            elapse(migration._fence_window(context) + 600)
            fenced["switch"] = follow.fence_active(home)
            return super().switch(context)

        def verify(self, context: migration.Context) -> list[dict[str, Any]]:
            fenced["verify"] = follow.fence_active(home)
            return super().verify(context)

        def unswitch(self, context: migration.Context) -> dict[str, Any]:
            elapse(migration._fence_window(context) + 600)
            fenced["unswitch"] = follow.fence_active(home)
            return super().unswitch(context)

        def restored(self, context: migration.Context) -> dict[str, Any]:
            fenced["restored"] = follow.fence_active(home)
            return super().restored(context)

    result = run(migration.apply, home, Slow(home, problems=({"reason": "x"},)))

    assert result["outcome"] == "failed", result
    assert selector(home) == "legacy\n"
    assert fenced == {"switch": True, "verify": True, "unswitch": True, "restored": True}
    assert "fenceRenewalErrors" not in result, result
    assert not any(thread.name == "footprint-fence" for thread in threading.enumerate())
    assert not (follow.folder(home) / "fence").exists()


def test_a_reverted_switch_maps_only_back_to_the_selected_side(home: Path) -> None:
    legacy_profile(home)
    steps = FakeSteps(home, problems=({"reason": "launcher-missing"},))

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert selector(home) == "legacy\n"
    # The record was published before the selector commit; the reverted selector
    # sends anything the incoming services pinned back to the legacy side.
    record = follow.read_selected(home)
    assert record is not None and record["migrationId"] == result["migrationId"]
    assert _resolved(home) == (home / _LEGACY, home / _LEGACY)
    assert not (follow.folder(home) / "fence").exists()


def test_a_reverted_rollback_keeps_the_forward_mapping(home: Path) -> None:
    legacy_profile(home)
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    before = follow.mapping(home)

    result = run(migration.rollback, home, FakeSteps(home, problems=({"reason": "x"},)))

    assert result["outcome"] == "failed", result
    assert selector(home) == "new\n"
    assert follow.mapping(home) == before
    assert _resolved(home) == (home / _NEW, home / _NEW)


def test_a_kept_switch_keeps_the_published_record(home: Path) -> None:
    legacy_profile(home)
    steps = FakeSteps(
        home, problems=({"reason": "launcher-missing"},),
        unswitch_error=RuntimeError("service would not stop"),
    )

    result = run(migration.apply, home, steps)

    assert result["resumeSkipped"] == "switch-committed", result
    assert selector(home) == "new\n"
    record = follow.read_selected(home)
    assert record is not None and record["migrationId"] == result["migrationId"]
    assert "followError" not in journal(result)
    assert _resolved(home) == (home / _NEW, home / _NEW)


def test_a_stop_before_copy_lowers_the_fence_and_publishes_nothing(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    holder = processes.ProcessInfo(
        pid=4242, parent=1,
        exe=str(home / ".agent-dispatch" / "versions" / "0.1.0" / "python.exe"),
        cmdline="python.exe -m agent_dispatch",
    )

    result = run(migration.apply, home, FakeSteps(home), enumerator=lambda: [holder])

    assert result["outcome"] == "stopped-before-copy", json.dumps(result)
    assert not (follow.folder(home) / "fence").exists()
    assert follow.read_selected(home) is None
    assert not (home / ".copilot-extensions" / "install-footprint").exists()

def _fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    clock = [follow.now()]
    monkeypatch.setattr(follow, "now", lambda: clock[0])
    return clock


def test_a_long_copy_keeps_renewing_the_fence(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    clock = _fake_clock(monkeypatch)
    copy_file = getattr(states, "copy_file")
    copied: list[str] = []

    def slow_copy(*args: Any, **kwargs: Any) -> Any:
        copied.append(str(args[0]))
        clock[0] += 700.0
        return copy_file(*args, **kwargs)

    monkeypatch.setattr(states, "copy_file", slow_copy)
    fenced: dict[str, bool] = {}

    class Watching(FakeSteps):
        def verify(self, context: migration.Context) -> list[dict[str, Any]]:
            fenced["verify"] = follow.fence_active(home)
            return super().verify(context)

    result = run(migration.apply, home, Watching(home))

    assert result["outcome"] == "applied", result
    # The copy outlasted the fence window several times over; renewals held it.
    assert len(copied) * 700.0 > 2 * migration._FENCE_MARGIN_SECONDS, copied
    assert fenced == {"verify": True}
    assert selector(home) == "new\n"


@pytest.mark.parametrize("persistent", [False, True])
def test_copy_retries_io_until_its_fence_margin_and_journals_the_error(
    home: Path, monkeypatch: pytest.MonkeyPatch, persistent: bool,
) -> None:
    legacy_profile(home)
    clock = _fake_clock(monkeypatch)
    monkeypatch.setattr(migration, "_FENCE_MARGIN_SECONDS", 45)
    monkeypatch.setattr(time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))
    original_copy, original_replace = getattr(states, "copy_file"), follow._replace
    boundary: list[float] = []
    attempted: list[float] = []

    def copy(*args: Any, **kwargs: Any) -> Any:
        if not boundary:
            fence = follow.read_fence(home)
            assert fence is not None
            boundary.append(fence["expiresAt"] - 5)
            clock[0] += 31
        return original_copy(*args, **kwargs)

    def replace(src: str, dst: Path, attempts: int = 40) -> None:
        if dst.name == "fence" and boundary:
            attempted.append(clock[0])
            if persistent or len(attempted) <= 6:
                raise PermissionError("fixture renewal sharing violation")
        original_replace(src, dst, attempts)

    monkeypatch.setattr(states, "copy_file", copy)
    monkeypatch.setattr(follow, "_replace", replace)
    steps = FakeSteps(home)
    result = run(migration.apply, home, steps)
    recorded = journal(result)
    assert "fixture renewal sharing violation" in recorded["fenceRenewalErrors"][0]
    assert attempted[6] - attempted[0] > 1
    if persistent:
        assert result["outcome"] == "failed" and "renewal safety margin" in result["error"]
        assert max(attempted) < boundary[0]
        assert migration.read_selector(home) == "legacy" and "switch" not in steps.calls
        assert recorded["state"] == "failed"
    else:
        assert result["outcome"] == "applied" and migration.read_selector(home) == "new"


def test_a_fence_that_lapsed_during_the_copy_switches_nothing(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    clock = _fake_clock(monkeypatch)
    copy_forward = states.copy_forward

    def stalled(*args: Any, **kwargs: Any) -> None:
        copy_forward(*args, **kwargs)
        clock[0] += 10 * migration._FENCE_MARGIN_SECONDS

    monkeypatch.setattr(states, "copy_forward", stalled)
    steps = FakeSteps(home)

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert "lapsed" in json.dumps(result)
    assert migration.read_selector(home) == "legacy"
    assert "switch" not in steps.calls and "resume" in steps.calls
    recorded = journal(result)
    assert recorded["state"] == "failed"
    assert recorded["problems"] == [{"reason": "fence-lapsed"}]
    assert follow.read_selected(home) is None
    assert not (follow.folder(home) / "fence").exists()
