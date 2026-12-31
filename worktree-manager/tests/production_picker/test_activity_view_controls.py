"""Conversation recency and native, selection-safe list controls."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Protocol, TypedDict, cast

import pytest
from rich.text import Text
from textual.pilot import Pilot
from textual.widgets import OptionList

from worktree_manager.production_picker.picker_tui import capture, derive
from worktree_manager.production_picker.picker_tui.deferred_row import DeferredRow
from worktree_manager.production_picker.picker_tui.engine import PickerApp, PickerScreen
from worktree_manager.production_picker.picker_tui.engine_regions import _PickerNativeData
from worktree_manager.production_picker.picker_tui.selection import ListSelection

if TYPE_CHECKING:
    from typing_extensions import Self

_Record = dict[str, object]
_wait_for_initial_setup: Callable[[PickerScreen, Pilot[object]], Awaitable[None]] = (
    capture._wait_for_initial_setup
)


class _ActivityRow(TypedDict):
    id: str
    raw: _Record
    selection_id: str


class _ActivityControls(Protocol):
    @property
    def wt_sel(self) -> ListSelection: ...

    def setup_sync_for_tests(self) -> None: ...
    def local_index(self) -> int: ...
    def _sync_focus_to_sel(self) -> None: ...
    def _wt_remap(self, update: Callable[[], None], /) -> None: ...
    def _wt_visible_records(self) -> list[_ActivityRow]: ...
    def _selected_record(self) -> _ActivityRow | None: ...
    def list_records(self) -> list[_ActivityRow]: ...
    def current_list_visible(self) -> tuple[object, Sequence[tuple[str, list[_ActivityRow]]]]: ...


def _activity_controls(screen: PickerScreen) -> _ActivityControls:
    return cast(_ActivityControls, screen)


def _selected_id(controls: _ActivityControls) -> str:
    row = controls._selected_record()
    assert row is not None
    return row["selection_id"]


def _set_last_message_at(raw: _Record, timestamp: str) -> None:
    activity = cast(_Record, raw["message_activity"])
    activity["last_message_at"] = timestamp


@pytest.mark.parametrize("activity,expected", [
    ({"version": 1, "last_message_at": "2026-11-06T17:59:00-07:00"}, "1m"),
    ({"version": 1, "last_message_at": "2026-11-07T01:00:00Z"}, "0m"),
    ({"version": 2, "last_message_at": "2026-11-07T00:59:00Z"}, "2h"),
    ({"version": 1, "last_message_at": "invalid"}, "2h"),
    (None, "2h"),
])
def test_used_display_and_sort_share_message_instant_with_legacy_fallback(
    monkeypatch: pytest.MonkeyPatch, activity: _Record | None, expected: str,
) -> None:
    now = datetime.fromisoformat("2026-11-07T01:00:00+00:00").astimezone().replace(tzinfo=None)
    monkeypatch.setattr(derive, "NOW", now)
    raw = {
        "id": "fixture-one", "status": "active", "state": "wip",
        "started_at": "2026-11-01T00:00:00Z",
        "last_resumed_at": "2026-11-06T23:00:00Z", "message_activity": activity,
    }
    row = derive.norm(raw, "host", "Win")
    assert row["used"] == expected
    expected_seconds = {"1m": 60, "0m": 0, "2h": 7200}[expected]
    assert derive._last_active_secs(row) == expected_seconds
    assert derive.time_fields(raw)["used_at"] == row["used_at"]


def test_invalid_legacy_resume_falls_back_to_the_same_valid_instant_for_display_and_sort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(derive, "NOW", datetime(2026, 11, 7, 1))
    row = derive.norm({
        "id": "fixture-one", "status": "active", "state": "wip",
        "last_resumed_at": "invalid", "started_at": "2026-11-07T00:00:00",
    }, "host", "Win")
    assert row["used"] == "1h"
    assert derive._last_active_secs(row) == 3600


def test_producer_normalizes_naive_message_before_another_timezone_consumes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import sessions_messages as messages

    class ProducerDateTime(datetime):
        def astimezone(self, tz: tzinfo | None = None) -> Self:
            if self.tzinfo is None:
                return self.replace(tzinfo=timezone(timedelta(hours=-7))).astimezone(tz)
            return super().astimezone(tz)

    monkeypatch.setattr(messages, "datetime", ProducerDateTime)
    (tmp_path / "events.jsonl").write_text(json.dumps({
        "type": "user.message", "timestamp": "2026-11-06T18:00:00",
    }) + "\n", encoding="utf-8")
    _turns, published = messages.read(tmp_path)
    assert published == "2026-11-07T01:00:00+00:00"
    assert json.loads((tmp_path / ".aw-turns.json").read_text())["last_message_at"] == published
    monkeypatch.setattr(derive, "NOW", datetime(2026, 11, 7, 1, 1, tzinfo=timezone.utc))
    raw = {"message_activity": {"version": 1, "last_message_at": published}}
    assert derive._last_active_secs(raw) == 60
    assert derive._last_active_display(raw) == "1m"


def test_used_and_sort_compare_utc_instants_across_repeated_dst_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(derive, "NOW", datetime.fromisoformat("2026-11-01T02:10:00-05:00"))
    rows = [
        {"id": name, "message_activity": {"version": 1, "last_message_at": timestamp}}
        for name, timestamp in (
            ("old", "2026-11-01T01:50:00-04:00"),
            ("newer", "2026-11-01T01:10:00-05:00"),
            ("newest", "2026-11-01T01:50:00-05:00"),
        )
    ]
    assert [derive._last_active_secs(row) for row in rows] == [4800, 3600, 1200]
    assert [derive._last_active_display(row) for row in rows] == ["1h", "1h", "20m"]
    assert [row["id"] for row in sorted(rows, key=derive._last_active_secs)] == ["newest", "newer", "old"]


def test_unchanged_live_ticks_skip_row_remapping_but_real_reorder_keeps_focus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(derive, "NOW", datetime(2026, 11, 7, 1))
    local = ("fixture-host", "Win")
    raws: list[_Record] = [
        {"id": name, "title": name, "state": "wip", "status": "active", "session_count": 1,
         "started_at": "2026-11-01T00:00:00",
         "message_activity": {"version": 1, "last_message_at": timestamp}}
        for name, timestamp in (
            ("focused", "2026-11-07T00:59:00"),
            ("other", "2026-11-07T00:50:00"),
        )
    ]
    source = SimpleNamespace(
        LOCAL=local, LOCAL_LABEL="Fixture", bucket=derive.bucket, for_machine=derive.for_machine,
        machines=lambda: [("Fixture", *local, True)],
        load=lambda: [derive.norm(raw, *local) for raw in raws],
    )
    screen = PickerScreen(source, live=False)
    controls = _activity_controls(screen)
    controls.setup_sync_for_tests()
    screen.update_state = "idle"
    incoming = source.load()
    screen.live = True
    screen.loader = SimpleNamespace(
        records=lambda: [dict(row) for row in incoming], counts=lambda: (1, 0, 0),
        authoritative_source_ids=lambda: {row["source_id"] for row in incoming},
    )
    screen.sel, screen.wt_anchor, screen.frame = ("L", 0), 0, 1
    focused = _selected_id(controls)
    controls.wt_sel.replace({focused})
    remaps: list[bool] = []
    refreshes: list[object] = []
    original = controls._wt_remap

    def remap(fn: Callable[[], None]) -> None:
        remaps.append(True)
        original(fn)

    monkeypatch.setattr(screen, "_wt_remap", remap)
    monkeypatch.setattr(screen, "refresh", lambda **kwargs: refreshes.append(kwargs.get("cause")))
    for method in ("_maybe_repoll", "_maybe_repoll_pivot", "_maybe_refresh_worker_pivots"):
        monkeypatch.setattr(screen, method, lambda: None)
    for _ in range(3):
        screen._tick()
    assert not remaps
    assert not refreshes
    _set_last_message_at(raws[1], "2026-11-07T01:00:00")
    incoming = source.load()
    screen.frame = 0
    screen._tick()
    assert remaps == [True]
    assert refreshes == [None]
    assert screen.sel == ("L", 1)
    assert _selected_id(controls) == focused
    assert screen.wt_anchor is not None
    assert controls._wt_visible_records()[screen.wt_anchor]["selection_id"] == focused
    assert controls.wt_sel.ids == {focused}


@pytest.mark.parametrize("width", [48, 118])
def test_native_controls_combine_completed_preserve_focus_and_disclose_hidden_live(
    monkeypatch: pytest.MonkeyPatch, width: int,
) -> None:
    monkeypatch.setattr(derive, "NOW", datetime(2026, 11, 7, 1))
    local = ("fixture-host", "Win")
    raws: list[_Record] = [
        {"id": "fixture-live", "title": "Live", "state": "active", "mux_session": True},
        {"id": "fixture-wip", "title": "Zeta unfinished", "state": "wip",
         "message_activity": {"version": 1, "last_message_at": "2026-11-07T00:50:00"}},
        {"id": "fixture-done", "title": "Alpha completed", "state": "completed",
         "message_activity": {"version": 1, "last_message_at": "2026-11-07T00:59:00"}},
    ]
    for raw in raws:
        raw.update(status="active", started_at="2026-11-01T00:00:00", session_count=1)
    source = SimpleNamespace(
        LOCAL=local, LOCAL_LABEL="Fixture", bucket=derive.bucket, for_machine=derive.for_machine,
        is_local=lambda m, e: (m, e) == local,
        machines=lambda: [("Fixture", *local, True)],
        load=lambda: [derive.norm(raw, *local) for raw in raws],
    )

    async def run() -> None:
        app = PickerApp(source, live=False)
        async with app.run_test(size=(width, 32)) as pilot:
            scr = app.query_one(PickerScreen)
            controls = _activity_controls(scr)
            await _wait_for_initial_setup(scr, pilot)
            await pilot.pause()
            scr.machine_idx = controls.local_index()
            scr.refresh()
            native = scr.query_one("#nf-body-data", _PickerNativeData)
            native.focus()
            await pilot.pause()
            await pilot.press("home", "down")
            sections = [(name, rows) for name, rows in controls.current_list_visible()[1] if rows]
            assert [name for name, _ in sections] == ["Active", "Recent"]
            assert [row["raw"]["id"] for row in sections[1][1]] == ["fixture-done", "fixture-wip"]
            selected = controls._wt_visible_records()[1]["selection_id"]
            assert _selected_id(controls) == selected
            assert selected in controls.wt_sel.ids
            await pilot.press("space")
            assert selected not in controls.wt_sel.ids
            native._sync_from_sel()
            highlighted = native.highlighted
            assert highlighted is not None
            stale_highlight = OptionList.OptionHighlighted(
                native, native.get_option_at_index(highlighted), highlighted,
            )
            _set_last_message_at(raws[1], "2026-11-07T01:00:00")
            controls._wt_remap(lambda: setattr(scr, "data", source.load()))
            scr.refresh()
            await pilot.pause()
            native = scr.query_one("#nf-body-data", _PickerNativeData)
            visible_keys = [row["selection_id"] for row in controls._wt_visible_records()]
            assert list(native._l_rows) == visible_keys
            assert _selected_id(controls) == selected
            assert scr.sel == ("L", 2)
            native.post_message(stale_highlight)
            await pilot.pause()
            assert _selected_id(controls) == selected
            await pilot.press("space", "s", "g")
            await pilot.pause()
            assert _selected_id(controls) == selected
            assert selected in controls.wt_sel.ids
            assert scr.wt_anchor is not None
            assert controls._wt_visible_records()[scr.wt_anchor]["selection_id"] == selected
            assert scr.list_view.group_index == 1
            assert "1 active" in scr.status_text().plain
            assert "1 unfinished" in scr.status_text().plain
            assert "1 completed" in scr.status_text().plain
            await pilot.press("f", "f", "f")
            await pilot.pause()
            assert [row["raw"]["id"] for row in controls._wt_visible_records()] == ["fixture-done"]
            assert len(controls.list_records()) == 3
            assert "completed (live hidden)" in scr._cmd_bar_row(width).plain
            assert selected in controls.wt_sel.ids
            await pilot.press("escape")
            await pilot.pause()
            assert scr.list_view.status_index == 0
            assert len(controls._wt_visible_records()) == 3

    asyncio.run(run())


def test_same_id_cross_source_reorder_keeps_native_display_and_action_target_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(derive, "NOW", datetime(2026, 11, 7, 1))
    local = ("fixture-a", "Win")
    machines = [local, ("fixture-b", "Win")]
    raws: list[_Record] = [
        {"id": "same-worktree", "title": title, "state": "wip", "status": "active",
         "started_at": "2026-11-01T00:00:00", "session_count": 1,
         "message_activity": {"version": 1, "last_message_at": timestamp}}
        for title, timestamp in (
            ("Source A target", "2026-11-07T00:59:00"),
            ("Source B target", "2026-11-07T00:50:00"),
        )
    ]
    source = SimpleNamespace(
        LOCAL=local, LOCAL_LABEL="Fixture", bucket=derive.bucket, for_machine=derive.for_machine,
        is_local=lambda m, e: (m, e) == local,
        machines=lambda: [(m, m, e, True) for m, e in machines],
        load=lambda: [derive.norm(raw, *machine) for raw, machine in zip(raws, machines)],
    )

    async def run() -> None:
        app = PickerApp(source, live=False)
        async with app.run_test(size=(118, 32)) as pilot:
            scr = app.query_one(PickerScreen)
            controls = _activity_controls(scr)
            await _wait_for_initial_setup(scr, pilot)
            scr.machine_idx = 0
            scr.load_delay = {index: 0 for index in scr.load_delay}
            scr.sel, scr.wt_anchor = ("L", 0), 0
            scr.refresh()
            controls._sync_focus_to_sel()
            await pilot.pause()
            before = [row["selection_id"] for row in controls._wt_visible_records()]
            assert len(before) == 2 and before[0] != before[1]
            controls.wt_sel.replace({before[0]})
            _set_last_message_at(raws[1], "2026-11-07T01:00:00")
            controls._wt_remap(lambda: setattr(scr, "data", source.load()))
            scr.refresh()
            await pilot.pause()
            native = scr.query_one("#nf-body-data", _PickerNativeData)
            assert [row["selection_id"] for row in controls._wt_visible_records()] == before[::-1]
            assert list(native._l_rows) == before[::-1]
            assert _selected_id(controls) == before[0]
            assert scr.wt_anchor is not None
            assert controls._wt_visible_records()[scr.wt_anchor]["selection_id"] == before[0]
            assert controls.wt_sel.ids == {before[0]}
            highlighted = native.highlighted
            assert highlighted == native._stops.index(scr.sel)
            prompt = native.get_option_at_index(highlighted + 1).prompt
            assert isinstance(prompt, (Text, DeferredRow))
            assert "Source A target" in prompt.plain

    asyncio.run(run())


def test_live_status_filter_preserves_finalized_attached_mux(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import __main__ as main, git_ops, tracking

    monkeypatch.setattr(derive, "NOW", datetime(2026, 11, 7, 1))
    monkeypatch.setattr("agent_worktrees.finalized_checkout.matches", lambda record: True)
    local = ("fixture-host", "Win")
    record = tracking.WorktreeRecord(
        worktree_id="fixture-final", branch="worktree/fixture-final",
        worktree_path=str(Path("fixture-checkout").resolve()), repo="fixture",
        machine=local[0], platform="windows", started_at="2026-11-01T00:00:00",
        last_resumed_at="", resume_count=0, title="Fixture",
        status="finalized", completed_at=None,
    )
    raw = main._worktree_to_dict(record, state_info=git_ops.WorktreeStateInfo(
        state=git_ops.WorktreeState.COMPLETED,
    ))
    rows = [
        derive.norm({
            **raw, "id": name, "title": name, "session_count": 1,
            "mux_session": live, "mux_attached": live,
        }, *local)
        for name, live in (("final-live", True), ("final-stopped", False))
    ]
    assert rows[0]["state"] == "FINAL" and rows[0]["mux_live"]
    source = SimpleNamespace(
        LOCAL=local, LOCAL_LABEL="Fixture", bucket=derive.bucket, for_machine=derive.for_machine,
        is_local=lambda m, e: (m, e) == local,
        machines=lambda: [("Fixture", *local, True)], load=lambda: rows,
    )

    async def run() -> None:
        app = PickerApp(source, live=False)
        async with app.run_test(size=(118, 32)) as pilot:
            scr = app.query_one(PickerScreen)
            controls = _activity_controls(scr)
            await _wait_for_initial_setup(scr, pilot)
            scr.list_view.status_index = 1
            scr.refresh()
            await pilot.pause()
            assert [row["id"] for row in controls._wt_visible_records()] == ["final-live"]
            scr.list_view.status_index = 3
            assert {row["id"] for row in controls._wt_visible_records()} == {"final-live", "final-stopped"}

    asyncio.run(run())
