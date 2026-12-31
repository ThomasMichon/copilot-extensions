"""Headless render test for the ported Worktree Picker TUI (slice 1).

Hermetic: drives the engine over a fixture source (no real tracking/git/SSH),
asserting it boots and renders real-shaped records with the canonical state
vocabulary.
"""
from __future__ import annotations

import asyncio
import datetime
import io
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import types
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import Any, Concatenate, ParamSpec, Protocol, TypeVar, cast

import pytest

# The picker engine is backed by Textual (a declared runtime dependency). When
# the suite runs in a partial/dev environment that has not installed the heavy
# TUI dep yet, skip this module rather than aborting collection of the entire
# suite with a module-level ImportError.
pytest.importorskip("textual", reason="textual not installed (optional TUI dep)")

from rich.style import Style  # noqa: E402
from rich.text import Text  # noqa: E402
from textual.pilot import Pilot  # noqa: E402

from worktree_manager.production_picker.picker_tui import derive  # noqa: E402
from worktree_manager.production_picker.picker_tui import capture as pcap  # noqa: E402
from worktree_manager.production_picker.picker_tui.engine import (  # noqa: E402
    PickerApp,
    PickerScreen,
)
from worktree_manager.production_picker.picker_tui.engine_dialogs import (  # noqa: E402
    CfgMenuScreen,
    MaintMenuScreen,
    ProfConfirmScreen,
    ScopeDlgScreen,
    SubMenuScreen,
    TaskMenuScreen,
)
from worktree_manager.production_picker.picker_tui.engine_live_screens import (  # noqa: E402
    MsgViewScreen,
    ProgressScreen,
    SessionsViewScreen,
)
from worktree_manager.production_picker.picker_tui.engine_regions import (  # noqa: E402
    _PickerButtons,
    _PickerNativeData,
)
from worktree_manager.production_picker.picker_tui.engine_render_types import Stop  # noqa: E402
from worktree_manager.production_picker.picker_tui.pivot_manifest import PivotAction  # noqa: E402
from worktree_manager.production_picker.picker_tui.selection import ListSelection  # noqa: E402

_RunTestParams = ParamSpec("_RunTestParams")
_Result = TypeVar("_Result")
_PickerPilot = Pilot[Any]
_Record = dict[str, Any]


class _FixtureSource(types.SimpleNamespace):
    LOCAL: tuple[str, str]
    LOCAL_LABEL: str
    is_local: Callable[[str, str], bool]
    machines: Callable[[], list[tuple[str, str, str, bool]]]
    load: Callable[[], list[_Record]]


class _TaskSelection(Protocol):
    def _task_rows(self) -> list[_Record]: ...

    def _selected_task(self) -> _Record | None: ...

    def _pivot_view_actions(self) -> list[PivotAction]: ...


class _WorktreeList(Protocol):
    @property
    def wt_sel(self) -> ListSelection: ...

    def local_index(self) -> int: ...
    def list_records(self) -> list[_Record]: ...
    def cleanup_rows(self) -> list[_Record]: ...
    def _scope_data(self) -> list[_Record]: ...
    def _wt_visible_records(self) -> list[_Record]: ...
    def _wt_track_focus(self) -> None: ...
    def _reconcile_wt_sel(self) -> None: ...
    def _process_pending_wt_reconcile(self) -> None: ...


class _WorktreeControls(Protocol):
    """The picker controls exercised directly rather than through Textual."""

    def setup_sync_for_tests(self) -> None: ...
    def button_set(self) -> list[str]: ...
    def stops(self) -> list[Stop]: ...
    def region_heads(self) -> list[Stop]: ...
    def _left_pivots(self) -> list[int]: ...
    def _config_pivots(self) -> list[int]: ...
    def _pivot_machine(self) -> str | None: ...
    def _kind(self, idx: int | None = None) -> str: ...
    def _activate(self) -> None: ...
    def _rotate_machine(self, d: int) -> None: ...
    def _machine_index_for(self, machine: str, env: str, source_id: str | None = None) -> int | None: ...
    def new_worktree_row(self, width: int, focus: bool, active_idx: int) -> Text: ...
    def _submenu_target(self) -> _Record | None: ...
    def _open_submenu(self) -> None: ...
    def _open_wt_action_menu(self) -> None: ...
    def _cleanable(self, rec: _Record) -> bool: ...
    def _open_cleanup(self, ids: set[str] | None = None) -> None: ...
    def _run_maint_action(self, act: str, ids: set[str]) -> None: ...
    def _refresh_after_maint(self, p: _Record) -> None: ...
    def _advance_progress(self) -> None: ...
    def _start_stop(self, recs: list[_Record]) -> None: ...
    def _start_finalize(self, recs: list[_Record]) -> None: ...
    def _jump_to_worktree(self, wid: str, source_id: str | None = None) -> tuple[bool, str]: ...
    def _open_worktree_cli(self, wid: str, source_id: str | None = None) -> tuple[bool, str]: ...
    def _internal_pivot_action(self, verb: str, ctx: _Record) -> tuple[bool, str]: ...


def _worktree_list(screen: PickerScreen) -> _WorktreeList:
    return cast(_WorktreeList, screen)


def _worktree_controls(screen: PickerScreen) -> _WorktreeControls:
    return cast(_WorktreeControls, screen)


def _sync_run_bg(
    _label: str,
    work: Callable[[], _Result],
    done: Callable[[_Result], None] | None = None,
    **_kwargs: object,
) -> None:
    result = work()
    if done is not None:
        done(result)


@pytest.mark.parametrize("auth_state,label", [
    ("auth_required", "Sign in"), ("scope_blocked", "Authorize"),
], ids=["missing", "scope"])
@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
def test_codespaces_view_action_actual_click_and_modal(
    monkeypatch: pytest.MonkeyPatch, auth_state: str, label: str, outcome: str,
) -> None:
    from worktree_manager.pivot_progress import PivotProgressScreen
    from worktree_manager.production_picker.picker_tui.pivot_manifest import parse_manifest

    root = Path(__file__).resolve().parents[3]
    reg = parse_manifest(json.loads(
        (root / "plugins/agent-codespaces/pivots/agent-codespaces.json").read_text("utf-8"),
    ), name="codespaces-cta", source_path="fixture")
    release = threading.Event()
    calls: list[tuple[str, _Record, tuple[str, ...]]] = []

    class Runtime:
        def __init__(self) -> None:
            self.summary = {"auth_status": auth_state, "auth_account": "example-user",
                            "banner_text": "Authentication required"}
            self.invalidated = 0
            self.refreshed = 0
            self.authorized = False

        def get(self, _scope: object) -> tuple[str, list[_Record], str]:
            return "ready", [], ""

        def get_summary(self, _scope: object) -> dict[str, str]:
            return self.summary

        def ensure(self, _scope: object) -> None:
            if self.invalidated and self.authorized:
                self.refreshed += 1
                self.summary = {"auth_status": "ready", "auth_account": "example-user"}

        def invalidate(self, scope: object = None) -> None:
            self.invalidated += 1

        def close(self) -> None:
            release.set()

        def run_action_stream(
            self, action: PivotAction, ctx: Mapping[str, object],
            progress: Callable[[float | None, str], None], should_cancel: Callable[[], bool],
        ) -> tuple[bool, str]:
            calls.append((action.label, dict(ctx), action.run))
            progress(None, "Open https://github.com/login/device\nEnter ABCD-EFGH")
            while not release.wait(0.01):
                if should_cancel():
                    return False, "cancelled"
            self.authorized = outcome == "success"
            return outcome == "success", "Authorized" if outcome == "success" else "Vendor rejected authorization"

    runtime = Runtime()

    async def run() -> None:
        app = PickerApp(_fixture_source(), live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.pivots.append({"label": reg.label, "kind": "registered", "pivot": reg, "placement": "left"})
            scr.htabs.append(reg.label)
            scr._pivot_runtimes[reg.name] = runtime
            scr.htab = len(scr.pivots) - 1
            scr.refresh()
            await pilot.pause()
            tasks = cast(_TaskSelection, scr)
            assert tasks._task_rows() == []
            assert tasks._pivot_view_actions()[0].label == label
            assert calls == []
            from worktree_manager.production_picker.picker_tui.styles import C_BTN, C_BTN_SEL

            buttons = scr.query_one("#nf-buttons", _PickerButtons).render()
            offset = buttons.plain.index(label)
            assert buttons.get_style_at_offset(app.console, offset) in (
                Style.parse(C_BTN), Style.parse(C_BTN_SEL),
            )
            await pilot.click("#nf-buttons", offset=(4, 1))
            await pilot.pause()
            assert calls == [] and not isinstance(app.screen, PivotProgressScreen)
            await pilot.click("#nf-buttons", offset=(4, 0))
            for _ in range(40):
                await pilot.pause()
                if calls:
                    break
            assert isinstance(app.screen, PivotProgressScreen)
            assert calls[0][0] == label and calls[0][1]["auth_account"] == "example-user"
            assert "--user-initiated" in calls[0][2]
            assert "ABCD-EFGH" in str(app.screen.query_one("#view-progress").render())
            if outcome == "cancel":
                await pilot.press("escape")
            else:
                release.set()
            for _ in range(40):
                await pilot.pause()
                if app.screen.finished:
                    break
            assert app.screen.finished
            text = str(app.screen.query_one("#view-progress").render())
            assert ("Succeeded" if outcome == "success" else
                    "Failed" if outcome == "failure" else "Cancelled") in text
            assert bool(runtime.refreshed) == (outcome == "success")
            await pilot.click("#view-cancel")
            for _ in range(40):
                await pilot.pause(0.01)
                if not isinstance(app.screen, PivotProgressScreen):
                    break
            assert not isinstance(app.screen, PivotProgressScreen) and scr.is_mounted
            assert bool(tasks._pivot_view_actions()) == (outcome != "success")

    try:
        asyncio.run(run())
    finally:
        release.set()


def test_nonprogress_view_command_honors_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    from worktree_manager.production_picker.picker_tui.engine_action_confirm import ActionConfirmScreen
    from worktree_manager.production_picker.picker_tui.pivot_manifest import parse_manifest

    reg = parse_manifest({
        "label": "Example", "list": ["example-provider", "list"], "scope": "account",
        "view_actions": [{
            "label": "Remove", "run": ["example-provider", "remove"],
            "confirm": True,
        }],
    }, name="confirm-view", source_path="fixture")

    class Runtime:
        def ensure(self, _scope: object) -> None:
            pass

        def get(self, _scope: object) -> tuple[str, list[_Record], str]:
            return "ready", [], ""

        def get_summary(self, _scope: object) -> dict[str, str]:
            return {}

        def close(self) -> None:
            pass

    async def run() -> None:
        app = PickerApp(_fixture_source(), live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.pivots.append({"label": reg.label, "kind": "registered", "pivot": reg, "placement": "left"})
            scr.htabs.append(reg.label)
            scr._pivot_runtimes[reg.name] = Runtime()
            scr.htab = len(scr.pivots) - 1
            calls: list[tuple[object, ...]] = []
            monkeypatch.setattr(scr, "_run_task_action", lambda *args: calls.append(args))
            scr.refresh()
            await pilot.pause()
            await pilot.click("#nf-buttons", offset=(4, 0))
            await pilot.pause()
            assert isinstance(app.screen, ActionConfirmScreen)
            assert calls == []
            await pilot.press("enter")
            await pilot.pause()
            assert calls == []
            await pilot.click("#nf-buttons", offset=(4, 0))
            await pilot.pause()
            await pilot.press("left", "enter")
            await pilot.pause()
            assert len(calls) == 1

    asyncio.run(run())


@pytest.fixture(autouse=True)
def _bind_composer_project(_reset_active_project: None) -> None:
    from worktree_manager.production_picker import context

    context.set_project("demo")


def _quit_modal_open(scr: PickerScreen) -> bool:
    """True when the F4 QuitConfirmScreen modal is on the app's screen stack."""
    from worktree_manager.production_picker.picker_tui.engine import QuitConfirmScreen
    return any(isinstance(s, QuitConfirmScreen) for s in scr.app.screen_stack)


def _prof_modal(scr: PickerScreen) -> ProfConfirmScreen | None:
    """The F4 ProfConfirmScreen instance on the app's screen stack, or None."""
    for s in scr.app.screen_stack:
        if isinstance(s, ProfConfirmScreen):
            return s
    return None


def _prof_modal_open(scr: PickerScreen) -> bool:
    """True when the F4 ProfConfirmScreen (Profiles Apply confirm) is stacked."""
    return _prof_modal(scr) is not None


def _task_menu(scr: PickerScreen) -> TaskMenuScreen | None:
    """The F4 TaskMenuScreen instance on the app's screen stack, or None."""
    for s in scr.app.screen_stack:
        if isinstance(s, TaskMenuScreen):
            return s
    return None


def _task_menu_open(scr: PickerScreen) -> bool:
    """True when the F4 TaskMenuScreen (registered-pivot action menu) is stacked."""
    return _task_menu(scr) is not None


async def _open_task_menu_and_wait(scr: PickerScreen, pilot: _PickerPilot, *, row: int) -> None:
    """Render the seeded pivot, focus its native task row, and activate it."""
    scr.refresh()
    await pilot.pause()
    body = scr.query_one("#nf-body-data", _PickerNativeData)
    body.focus()
    body.highlighted = body._stops.index(("T", row))
    await pilot.pause()
    assert body.has_focus and scr.sel == ("T", row)
    tasks = cast(_TaskSelection, scr)
    assert tasks._selected_task() == tasks._task_rows()[row]
    await pilot.press("enter")
    for _ in range(50):
        await pilot.pause()
        if _task_menu(scr) is not None:
            return


async def _wait_for_confirm_screen(app: PickerApp, pilot: _PickerPilot) -> None:
    """Poll briefly for ``ActionConfirmScreen`` to actually mount -- the same
    pre-existing load-sensitive mount-timing class ``_open_task_menu_and_wait``
    documents; one ``pilot.pause()`` is not always enough under load."""
    from worktree_manager.production_picker.picker_tui.engine import ActionConfirmScreen
    for _ in range(50):
        await pilot.pause()
        if isinstance(app.screen, ActionConfirmScreen):
            return


def _cfg_menu(scr: PickerScreen) -> CfgMenuScreen | None:
    """The F4 CfgMenuScreen instance on the app's screen stack, or None."""
    for s in scr.app.screen_stack:
        if isinstance(s, CfgMenuScreen):
            return s
    return None


def _cfg_menu_open(scr: PickerScreen) -> bool:
    """True when the F4 CfgMenuScreen (⚙ Configuration menu) is stacked."""
    return _cfg_menu(scr) is not None


def _maint_menu(scr: PickerScreen) -> MaintMenuScreen | None:
    """The F4 MaintMenuScreen instance on the app's screen stack, or None."""
    for s in scr.app.screen_stack:
        if isinstance(s, MaintMenuScreen):
            return s
    return None


def _maint_menu_open(scr: PickerScreen) -> bool:
    """True when the F4 MaintMenuScreen (Maintenance actions menu) is stacked."""
    return _maint_menu(scr) is not None


def _sub_menu(scr: PickerScreen) -> SubMenuScreen | None:
    """The F4 SubMenuScreen instance on the app's screen stack, or None."""
    for s in scr.app.screen_stack:
        if isinstance(s, SubMenuScreen):
            return s
    return None


def _sub_menu_open(scr: PickerScreen) -> bool:
    """True when the F4 SubMenuScreen (per-worktree action menu) is stacked."""
    return _sub_menu(scr) is not None


def _scope_dlg(scr: PickerScreen) -> ScopeDlgScreen | None:
    """The F4 ScopeDlgScreen instance on the app's screen stack, or None."""
    for s in scr.app.screen_stack:
        if isinstance(s, ScopeDlgScreen):
            return s
    return None


def _scope_dlg_open(scr: PickerScreen) -> bool:
    """True when the F4 ScopeDlgScreen (Clean/Sync or New-worktree options) is stacked."""
    return _scope_dlg(scr) is not None


def _prompt_dlg(scr: PickerScreen) -> SubMenuScreen | None:
    """The Actions menu with an inline Resume prompt, or None."""
    for s in scr.app.screen_stack:
        if isinstance(s, SubMenuScreen) and s._can_prompt():
            return s
    return None


def _progress_screen(scr: PickerScreen) -> ProgressScreen | None:
    """The F4 ProgressScreen instance on the app's screen stack, or None."""
    for s in scr.app.screen_stack:
        if isinstance(s, ProgressScreen):
            return s
    return None


def _progress_open(scr: PickerScreen) -> bool:
    """True when the F4 ProgressScreen (live maintenance/profiles run) is stacked."""
    return _progress_screen(scr) is not None


def _msgview_screen(scr: PickerScreen) -> MsgViewScreen | None:
    """The F4 MsgViewScreen instance on the app's screen stack, or None."""
    for s in scr.app.screen_stack:
        if isinstance(s, MsgViewScreen):
            return s
    return None


def _msgview_open(scr: PickerScreen) -> bool:
    """True when the F4 MsgViewScreen (recent-messages viewer) is stacked."""
    return _msgview_screen(scr) is not None


def _sessionsview_screen(scr: PickerScreen) -> SessionsViewScreen | None:
    """The SessionsViewScreen instance on the app's screen stack, or None."""
    for s in scr.app.screen_stack:
        if isinstance(s, SessionsViewScreen):
            return s
    return None


def _sessionsview_open(scr: PickerScreen) -> bool:
    """True when the "Sessions" sub-menu (SessionsViewScreen) is stacked."""
    return _sessionsview_screen(scr) is not None


def _fixture_source(*, active_lock: bool = False) -> _FixtureSource:
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws: list[_Record] = [
        {"id": "anomalous-potato-win-20260627-aaaa", "title": "Fix the thing",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "turn_count": 4, "state": "wip", "ahead": 2, "behind": 1,
         "mux_session": True, "mux_attached": True, "mux_clients": 1,
         "pr": {"number": 42, "state": "open"}},
        {"id": "anomalous-potato-win-20260620-bbbb", "title": "Old idle wt",
         "status": "active", "started_at": "2026-06-20T10:00:00",
         "turn_count": 0, "state": "unused"},
        {"id": "anomalous-potato-win-20260626-cccc", "title": "Done work",
         "status": "finalized", "completed_at": "2026-06-26T10:00:00",
         "started_at": "2026-06-25T10:00:00", "turn_count": 9,
         "state": "completed", "pr": {"number": 40, "state": "merged"}},
    ]
    if active_lock:
        raws[0]["session_lock_live"] = True
        # An own-branch open PR takes display precedence over ACTIVE.
        raws[0].pop("pr")
    src = _FixtureSource()
    src.LOCAL = local
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.is_local = lambda m, e: (m, e) == local
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]
    return src


async def _wait_for_initial_setup(
    pilot: _PickerPilot, scr: PickerScreen, *, timeout: float = 5.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = getattr(scr, "_setup_epoch", 0)
        failed = getattr(scr, "_setup_failed_epoch", 0)
        if current != 0 and getattr(scr, "_setup_applied_epoch", 0) == current:
            return
        if current != 0 and failed == current:
            raise AssertionError(
                "initial setup failed before the test reached a ready screen: "
                f"{getattr(scr, 'debug', 'unknown failure')}"
            )
        await pilot.pause()
        await asyncio.sleep(0.01)
    current = getattr(scr, "_setup_epoch", 0)
    applied = getattr(scr, "_setup_applied_epoch", 0)
    failed = getattr(scr, "_setup_failed_epoch", 0)
    raise AssertionError(
        "timed out waiting for setup epoch "
        f"{current} to finish (applied={applied}, failed={failed})"
    )


async def _wait_for_launch_confirmation(pilot: _PickerPilot) -> None:
    from worktree_manager.launch_confirmation import _SavingLaunch

    async def wait_until_saved() -> None:
        while any(isinstance(screen, _SavingLaunch) for screen in pilot.app.screen_stack):
            await pilot.pause(0.01)

    await asyncio.wait_for(wait_until_saved(), timeout=10)
    await pilot.pause()


async def _wait_for_picker_result(app: PickerApp, pilot: _PickerPilot) -> None:
    async def wait_until_saved() -> None:
        while app.result is None:
            await pilot.pause(0.01)

    await asyncio.wait_for(wait_until_saved(), timeout=10)


@pytest.fixture(autouse=True)
def _wait_for_non_live_run_test(monkeypatch: pytest.MonkeyPatch) -> None:
    def wait_for_setup(
        run_test: Callable[
            Concatenate[PickerApp, _RunTestParams], AbstractAsyncContextManager[_PickerPilot]
        ],
    ) -> Callable[
        Concatenate[PickerApp, _RunTestParams], AbstractAsyncContextManager[_PickerPilot]
    ]:
        def _run_test(
            app: PickerApp, /, *args: _RunTestParams.args, **kwargs: _RunTestParams.kwargs
        ) -> AbstractAsyncContextManager[_PickerPilot]:
            return _ReadyRunTest(app, run_test(app, *args, **kwargs))

        return _run_test

    monkeypatch.setattr(PickerApp, "run_test", wait_for_setup(PickerApp.run_test))


class _ReadyRunTest(AbstractAsyncContextManager[_PickerPilot]):
    def __init__(
        self, app: PickerApp, inner: AbstractAsyncContextManager[_PickerPilot]
    ) -> None:
        self._app = app
        self._inner = inner

    async def __aenter__(self) -> _PickerPilot:
        pilot = await self._inner.__aenter__()
        if not getattr(self._app, "_live", False):
            await _wait_for_initial_setup(pilot, self._app.query_one(PickerScreen))
        return pilot

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> bool | None:
        return await self._inner.__aexit__(exc_type, exc, tb)


def test_provider_source_tab_scopes_by_canonical_source_id() -> None:
    src = _fixture_source()
    provider_id = "provider-exec:example:target-1"
    provider_row = derive.norm(
        {
            "id": "provider-worktree-ffff",
            "title": "Provider work",
            "status": "active",
            "state": "wip",
            "session_count": 1,
        },
        "",
        "",
        source_kind="provider-exec",
        source_id=provider_id,
        source_label="Restricted target",
        source_capabilities={
            "messages": True,
            "refresh": True,
            "create": False,
            "cleanup": False,
            "sync": False,
        },
    )
    original_load = src.load
    machine_duplicate = derive.norm(
        {
            "id": "provider-worktree-ffff",
            "title": "Machine work",
            "status": "active",
            "state": "wip",
            "session_count": 1,
        },
        "anomalous-potato",
        "Win",
    )
    src.load = lambda: [*original_load(), machine_duplicate, provider_row]
    src.source_tabs = lambda: [
        {
            "label": "anomalous-potato Win",
            "machine": "anomalous-potato",
            "env": "Win",
            "ready": True,
            "source_kind": "machine-ssh",
            "source_id": "machine-ssh:anomalous-potato:win",
            "capabilities": {},
        },
        {
            "label": "Restricted target",
            "machine": "",
            "env": "",
            "ready": True,
            "source_kind": "provider-exec",
            "source_id": provider_id,
            "capabilities": provider_row["source_capabilities"],
        },
    ]

    screen = PickerScreen(src, live=False)
    _worktree_controls(screen).setup_sync_for_tests()
    screen.machine_idx = 2

    assert _worktree_list(screen)._scope_data() == [provider_row]
    assert _worktree_controls(screen).button_set() == []
    assert ("BTN", 0) not in _worktree_controls(screen).stops()
    assert ("BTN", 0) not in _worktree_controls(screen).region_heads()
    assert _worktree_controls(screen)._pivot_machine() is None
    assert screen._session_action_verbs(provider_row) == ["Messages", "Refresh"]
    screen.sel = ("M", 0)
    _worktree_controls(screen)._activate()
    assert screen.sel == ("L", 0)
    ok, message = _worktree_controls(screen)._open_worktree_cli(
        "provider-worktree-ffff",
        provider_id,
    )
    assert ok is False
    assert "read-only" in message
    ok, message = _worktree_controls(screen)._open_worktree_cli("provider-worktree-ffff")
    assert ok is False
    assert "ambiguous" in message


def test_setup_uses_one_source_snapshot_for_tabs_and_loader() -> None:
    src = _fixture_source()
    snapshot = (object(),)
    seen: list[tuple[str, tuple[object, ...] | None]] = []
    snapshot_calls = 0

    class _Loader:
        def start(self) -> None:
            seen.append(("start", None))

        def records(self) -> list[_Record]:
            return []

        def counts(self) -> tuple[int, int, int]:
            return (0, 1, 0)

    def source_snapshot() -> tuple[object, ...]:
        nonlocal snapshot_calls
        snapshot_calls += 1
        return snapshot

    def source_tabs(sources: tuple[object, ...]) -> list[_Record]:
        seen.append(("tabs", sources))
        return [{
            "label": "anomalous-potato Win",
            "machine": "anomalous-potato",
            "env": "Win",
            "ready": True,
            "source_kind": "machine-ssh",
            "source_id": "machine-ssh:anomalous-potato:win",
            "capabilities": {},
        }]

    def make_loader(sources: tuple[object, ...]) -> _Loader:
        seen.append(("loader", sources))
        return _Loader()

    src.source_snapshot = source_snapshot
    src.source_tabs = source_tabs
    src.make_loader = make_loader

    screen = PickerScreen(src, live=True)
    _worktree_controls(screen).setup_sync_for_tests()

    assert snapshot_calls == 1
    assert ("tabs", snapshot) in seen
    assert ("loader", snapshot) in seen


def test_provider_selection_does_not_collide_with_machine_id4(monkeypatch: pytest.MonkeyPatch) -> None:
    src = _fixture_source()
    provider_id = "provider-exec:example:target-1"
    provider_row = derive.norm(
        {
            "id": "provider-worktree-aaaa",
            "title": "Provider work",
            "status": "active",
            "state": "wip",
            "session_count": 1,
        },
        "",
        "",
        source_kind="provider-exec",
        source_id=provider_id,
        source_label="Restricted target",
        source_capabilities={
            "messages": True,
            "refresh": True,
            "create": False,
            "cleanup": False,
            "sync": False,
        },
    )
    original_load = src.load
    src.load = lambda: [*original_load(), provider_row]
    src.source_tabs = lambda: [
        {
            "label": "anomalous-potato Win",
            "machine": "anomalous-potato",
            "env": "Win",
            "ready": True,
            "source_kind": "machine-ssh",
            "source_id": "machine-ssh:anomalous-potato:win",
            "capabilities": {},
        },
        {
            "label": "Restricted target",
            "machine": "",
            "env": "",
            "ready": True,
            "source_kind": "provider-exec",
            "source_id": provider_id,
            "capabilities": provider_row["source_capabilities"],
        },
    ]

    screen = PickerScreen(src, live=False)
    _worktree_controls(screen).setup_sync_for_tests()
    monkeypatch.setattr(screen, "ready_source_ids", lambda: {
        "machine-ssh:anomalous-potato:win",
        provider_id,
    })
    monkeypatch.setattr(screen, "ready_envs", lambda: {("anomalous-potato", "Win")})
    screen.machine_idx = 0
    rows = _worktree_list(screen).list_records()
    provider_index = rows.index(provider_row)
    screen.sel = ("L", provider_index)
    _worktree_list(screen)._wt_track_focus()

    assert _worktree_list(screen).wt_sel == {provider_row["selection_id"]}
    assert _worktree_controls(screen)._submenu_target() is provider_row
    assert screen._session_action_verbs(_worktree_controls(screen)._submenu_target()) == [
        "Messages",
        "Refresh",
    ]

    opened: list[set[str] | None] = []
    monkeypatch.setattr(screen, "_open_cleanup", lambda *, ids=None: opened.append(ids))
    _worktree_controls(screen)._run_maint_action("Cleanup", _worktree_list(screen).wt_sel.ids)
    assert not opened
    assert screen.debug == "no eligible worktrees for cleanup"


def test_maintenance_eliminated_from_nav() -> None:
    """#1427: Maintenance is a hidden anchor -- off the left rail and not under
    Configuration; the Worktrees pivot carries bulk Clean/Sync buttons instead."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            maint = next(i for i, p in enumerate(scr.pivots)
                         if p["kind"] == "maintenance")
            assert scr.pivots[maint]["placement"] == "hidden"
            assert maint not in _worktree_controls(scr)._left_pivots()
            assert maint not in _worktree_controls(scr)._config_pivots()
            # Worktrees pivot now exposes the bulk Clean/Sync buttons.
            assert _worktree_controls(scr)._kind() == "worktrees"
            bset = _worktree_controls(scr).button_set()
            assert "K" in bset and "SY" in bset

    asyncio.run(run())


def test_worktrees_clean_button_opens_dialog() -> None:
    """Activating the Clean button on the Worktrees row opens the cleanup
    dialog (the state-quick-select mini-picker), not the old pivot (#1427)."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            scr.sel = ("BTN", 0)
            scr.btn_idx = _worktree_controls(scr).button_set().index("K")
            _worktree_controls(scr)._activate()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None                     # cleanup modal open
            # Its options are the state buckets (select all merged, unused, …).
            labels = [o["label"] for o in dlg._dlg["opts"]]
            assert any("Merged" in x for x in labels)

    asyncio.run(run())


def test_clean_focus_preview_dims_non_cleanable() -> None:
    """Focusing Clean dims worktree rows it would not touch (#1427)."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            scr.sel = ("BTN", 0)
            scr.btn_idx = _worktree_controls(scr).button_set().index("K")
            await pilot.pause()
            rows = {stop: v for v in scr.build_body(118)
                    if isinstance(stop := v.stop, tuple) and stop[0] == "L"}
            dimmed = {}
            for stop, vr in rows.items():
                rec = cast(_Record, vr.data)
                is_dim = any("grey35" in str(sp.style) for sp in cast(Text, vr.text).spans)
                dimmed[rec["id4"]] = (is_dim, _worktree_controls(scr)._cleanable(rec))
            # Every non-cleanable, non-selected row is dimmed; cleanable rows are not.
            for _id, (is_dim, cleanable) in dimmed.items():
                if not cleanable:
                    assert is_dim, f"{_id} should be dimmed"

    asyncio.run(run())


def test_submenu_cleanup_opens_scoped_dialog() -> None:
    """The per-worktree submenu Cleanup now runs the real op (scoped to that
    worktree), not a mock (#1427)."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            # Find a cleanable row and open its submenu.
            recs = _worktree_list(scr).list_records()
            ci = next(i for i, r in enumerate(recs) if _worktree_controls(scr)._cleanable(r))
            scr.sel = ("L", ci)
            _worktree_controls(scr)._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            assert "Cleanup" in menu._actions
            for _ in range(menu._actions.index("Cleanup")):
                await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()
            assert not _sub_menu_open(scr)
            assert _scope_dlg_open(scr)              # real scoped dialog opened

    asyncio.run(run())


def test_clean_modal_impact_list_reflects_buckets() -> None:
    """The Clean/Sync dialog is a native ScopeDlgScreen (#88 F4). Its read-only
    impact list names exactly the worktrees the enabled buckets select, and
    toggling a bucket OFF (via the real key pipeline) narrows that set live."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            scr.sel = ("BTN", 0)
            scr.btn_idx = _worktree_controls(scr).button_set().index("K")
            _worktree_controls(scr)._activate()                       # open the Clean modal
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            # The impact list matches the enabled-bucket union exactly.
            union = dlg._union()
            assert union                          # bulk default: safe buckets on
            rows = dlg._impact_fn(union)
            id4_by_key = {
                row["selection_id"]: row["id4"] for row in _worktree_list(scr).cleanup_rows()
            }
            assert {r[0] for r in rows} == {id4_by_key[key] for key in union}
            # Toggle the "Unused" bucket OFF through the real pipeline; the union
            # (and thus the impact list) narrows.
            ui = next(i for i, o in enumerate(dlg._dlg["opts"])
                      if o["label"] == "Unused")
            assert dlg._dlg["opts"][ui]["on"]     # on by default in the bulk path
            for _ in range(ui):
                await pilot.press("down")
            await pilot.press("space")            # toggle Unused OFF
            await pilot.pause()
            after = dlg._union()
            assert after < union
            assert {r[0] for r in dlg._impact_fn(after)} == {
                id4_by_key[key] for key in after
            }

    asyncio.run(run())


def test_clean_modal_confirm_runs_on_union() -> None:
    """Tabbing to Confirm and pressing Enter dismisses the modal and starts the
    maintenance progress run over the enabled-bucket union."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            scr.sel = ("BTN", 0)
            scr.btn_idx = _worktree_controls(scr).button_set().index("K")
            _worktree_controls(scr)._activate()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            union = set(dlg._union())
            assert union
            await pilot.press("tab")              # section 0 -> buttons (Confirm)
            await pilot.press("enter")            # Confirm
            await pilot.pause()
            assert not _scope_dlg_open(scr)       # modal dismissed
            assert scr.progress is not None       # run built
            assert {it["key"] for it in scr.progress["items"]} == union

    asyncio.run(run())


def test_clean_modal_cancel_is_noop() -> None:
    """Esc on the Clean modal dismisses it without starting any run."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            scr.sel = ("BTN", 0)
            scr.btn_idx = _worktree_controls(scr).button_set().index("K")
            _worktree_controls(scr)._activate()
            await pilot.pause()
            assert _scope_dlg_open(scr)
            await pilot.press("escape")
            await pilot.pause()
            assert not _scope_dlg_open(scr)
            assert scr.progress is None

    asyncio.run(run())


def test_progress_screen_confirm_gate_cancel_via_keyboard(monkeypatch: pytest.MonkeyPatch) -> None:
    """#88 F4: the maintenance progress run is a native ProgressScreen. A
    beyond-clean (gated) run opens the modal in its confirm-gate state; Esc
    through the real keyboard pipeline cancels it -- the screen dismisses and the
    engine clears the run without touching anything."""
    src = _maint_source()
    from worktree_manager.production_picker.picker_tui import data_ssh

    monkeypatch.setattr(data_ssh, "machine_key_map", lambda: {})

    async def run() -> None:
        app = PickerApp(src, live=False, mock_mode=True)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            _worktree_controls(scr)._open_cleanup()                   # bulk -> unused/convo -> gated
            await pilot.pause()
            assert _scope_dlg(scr) is not None
            await pilot.press("tab")              # section 0 -> Confirm button
            await pilot.press("enter")            # confirm scope -> gated run
            await pilot.pause()
            assert not _scope_dlg_open(scr)
            assert _progress_open(scr)            # native progress modal is up
            assert scr.progress["armed"] is False  # confirm gate, not started
            await pilot.press("escape")           # cancel the gate
            await pilot.pause()
            assert not _progress_open(scr)        # dismissed
            assert scr.progress is None
            assert "cancelled" in scr.debug

    asyncio.run(run())


def test_progress_screen_armed_run_advances_and_closes() -> None:
    """#88 F4: an armed (clean-only) run opens the native ProgressScreen live,
    advances the mock walker to done, and Enter through the real keyboard closes
    it -- the screen dismisses and the engine clears the run."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False, mock_mode=True)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            clean_key = next(
                row["selection_id"] for row in _worktree_list(scr).cleanup_rows()
                if row["id4"] == "cl00"
            )
            _worktree_controls(scr)._open_cleanup(ids={clean_key})    # clean bucket only -> armed
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            await pilot.press("tab")              # section 0 -> Confirm button
            await pilot.press("enter")            # confirm scope -> armed run
            await pilot.pause()
            assert not _scope_dlg_open(scr)
            assert _progress_open(scr)            # native progress modal is up
            assert scr.progress["armed"] is True
            # The screen's interval drives the mock walker; step it
            # deterministically here so the test doesn't depend on wall-clock.
            for _ in range(200):
                if scr.progress["done"]:
                    break
                _worktree_controls(scr)._advance_progress()
            assert scr.progress["done"] is True
            await pilot.press("enter")            # close the done run
            await pilot.pause()
            assert not _progress_open(scr)
            assert scr.progress is None

    asyncio.run(run())


# ── #2228 Phase 2b: unified Worktrees Space-select / Enter-action-menu ────────

def test_worktrees_space_toggles_selection() -> None:
    """Space on a Worktrees row toggles it in the list multi-select (not the
    old open-submenu behavior)."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            assert recs
            wid = recs[0]["selection_id"]
            scr.sel = ("L", 0)
            scr._dispatch_key("space")
            assert wid in _worktree_list(scr).wt_sel
            assert not _sub_menu_open(scr)        # Space no longer opens submenu
            scr._dispatch_key("space")
            assert wid not in _worktree_list(scr).wt_sel

    asyncio.run(run())


def test_worktrees_view_component_renders_body() -> None:
    """F5 slice 7: the Worktrees-list body is rendered by an encapsulated
    ``WorktreesView`` component, not inlined in ``build_body``. Assert (a) the
    engine exposes a ``worktrees_view`` component; (b) build_body routes the
    Worktrees body through the component, which emits the New-worktree button row
    (``("BTN", 0)``) and one ``("L", i)`` stop per worktree with grouped sections
    pinned. The multi-select state (``wt_sel`` / ``wt_anchor``) deliberately
    stays on the engine (threads through the shared focus/dispatch machinery)."""
    from worktree_manager.production_picker.picker_tui.engine import WorktreesView
    src = _maint_source()

    async def run() -> None:
            app = PickerApp(src, live=False)
            async with app.run_test(size=(118, 40)) as pilot:
                scr = app.query_one(PickerScreen)
                scr.machine_idx = _worktree_list(scr).local_index()
                scr.real_ops = True
                await pilot.pause()

                # (a) The component exists and owns the body render.
                assert isinstance(scr.worktrees_view, WorktreesView)
                assert hasattr(scr.worktrees_view, "build")
                # Multi-select state stays on the engine (not moved to the component).
                assert "wt_sel" in vars(scr)

                # (b) build_body routes the Worktrees body through the component,
                # emitting the button row + one ("L", i) stop per worktree, with
                # group sections pinned.
                vrows = scr.build_body(118)
                stops = [getattr(v, "stop", None) for v in vrows]
                assert ("BTN", 0) in stops
                n_rows = len(_worktree_list(scr).list_records())
                assert n_rows > 0
                assert sum(1 for s in stops if s and s[0] == "L") == n_rows
                assert any(
                    isinstance(v.stop, tuple) and v.stop[0] == "L"
                    and getattr(v, "pin_section", None) is not None
                    for v in vrows)

    asyncio.run(run())


def _resources_source() -> _FixtureSource:
    """One worktree carrying two held claims (a PR + a child worktree) and one
    released claim, plus a worktree with no claims at all -- exercises #6443/
    upstream #1979's asset-hint tile line and the action-menu asset detail."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws: list[_Record] = [
        {"id": "anomalous-potato-win-hasassets", "title": "Has assets",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "resources": [
             {"kind": "pr", "ref": "https://example/pulls/9",
              "state": "active"},
             {"kind": "worktree", "ref": "host/repo/wt-child",
              "state": "at-rest", "note": "child harness worktree"},
             {"kind": "ssh", "ref": "released-remote", "state": "released"},
         ]},
        {"id": "anomalous-potato-win-noassets", "title": "No assets",
         "status": "active", "started_at": "2026-06-27T16:00:00"},
    ]
    src = _FixtureSource()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]
    return src


def test_asset_hint_line_renders_only_held_claim_kinds() -> None:
    """#6443/upstream #1979, superseded by the "Title: Activity" simplification:
    the tile's detail line no longer spells out the per-kind hint at all --
    any held claim (active/at-rest; a released claim doesn't count) collapses
    to a single ``*`` on the title's own line. The bounded per-kind computation
    itself (``asset_hints``) is unchanged and still excludes released claims --
    it just isn't rendered inline anymore (see ``test_sub_menu_header_...``
    for where the full per-claim detail now lives)."""
    src = _resources_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = {r["title"]: r for r in _worktree_list(scr).list_records()}

            with_assets = recs["Has assets"]
            assert with_assets["asset_hints"]["hints"] == ["PR", "WT"]
            vrows = scr.build_body(118)
            idx = vrows.index(next(
                v for v in vrows if getattr(v, "data", None) is with_assets))
            detail_line = vrows[idx + 1].text.plain
            assert detail_line.rstrip().endswith("*")
            assert "PR" not in detail_line and "WT" not in detail_line
            assert "released-remote" not in detail_line

            no_assets = recs["No assets"]
            assert no_assets["asset_hints"] == {
                "hints": [], "overflow": 0, "details": []}
            no_assets_idx = vrows.index(next(
                v for v in vrows if getattr(v, "data", None) is no_assets))
            no_assets_detail = vrows[no_assets_idx + 1].text.plain
            assert not no_assets_detail.rstrip().endswith("*")

    asyncio.run(run())


def test_sub_menu_header_shows_full_asset_detail() -> None:
    """#6443/upstream #1979: full per-claim detail (kind + ref/note) is
    available in the row's action menu even though the tile line only shows
    bounded type/count hints -- the width-constrained-tile escape hatch."""
    src = _resources_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            idx = next(i for i, r in enumerate(recs)
                       if r["title"] == "Has assets")
            scr.sel = ("L", idx)
            scr._dispatch_key("enter")
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            # The menu's own header is now bounded to a count + pointer (the
            # fold-the-claims-list follow-up) -- the full per-claim detail
            # moved to the "View details" card below.
            header = menu._header().plain
            assert "2 held claims" in header
            assert "View details" in header
            assert "pr [active]: https://example/pulls/9" not in header
            assert "released-remote" not in header
            assert menu._actions[-1] == "View details"

            from worktree_manager.production_picker.picker_tui.engine import (
                WtDetailsScreen,
            )
            menu.dismiss(("View details", False, False))
            await pilot.pause()
            details = next(
                s for s in scr.app.screen_stack if isinstance(s, WtDetailsScreen))
            body = details._body().plain
            assert "pr [active]: https://example/pulls/9" in body
            assert "worktree [at-rest]: host/repo/wt-child — child harness worktree" in body
            assert "released-remote" not in body

    asyncio.run(run())


def _many_claims_source(n: int = 40) -> _FixtureSource:
    """A worktree carrying an unusually large number of held claims -- the
    exact overflow scenario the fold-the-claims-list follow-up fixes: the old
    inline "assets:" header listing would have pushed the Actions menu's
    always-needed verb list past the modal's max-height, with no scrollbar to
    recover it."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        {"id": "anomalous-potato-win-manyclaims", "title": "Many claims",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "resources": [
             {"kind": "pr", "ref": f"https://example/pulls/{i}", "state": "active"}
             for i in range(n)
         ]},
    ]
    src = _FixtureSource()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]
    return src


def test_sub_menu_header_never_grows_unbounded_with_many_claims() -> None:
    """A worktree with dozens of held claims must not blow the Actions menu's
    header past a handful of fixed lines: the core verb list (and "View
    details" itself) stays reachable without a scrollbar, and the FULL claim
    list is only ever rendered inside the "View details" card."""
    src = _many_claims_source(40)

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            idx = next(i for i, r in enumerate(recs) if r["title"] == "Many claims")
            scr.sel = ("L", idx)
            scr._dispatch_key("enter")
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            header_lines = menu._header().plain.splitlines()
            # Title + a handful of meta lines + the bounded claims-count line --
            # never one line per claim (40 claims would be 40+ lines).
            assert len(header_lines) <= 8
            assert "40 held claims" in menu._header().plain
            assert "View details" in menu._actions

            from worktree_manager.production_picker.picker_tui.engine import (
                WtDetailsScreen,
            )
            menu.dismiss(("View details", False, False))
            await pilot.pause()
            details = next(
                s for s in scr.app.screen_stack if isinstance(s, WtDetailsScreen))
            body = details._body().plain
            assert body.count("pr [active]:") == 40

    asyncio.run(run())


def test_worktrees_enter_without_selection_opens_submenu() -> None:
    """Enter on a row with no multi-selection opens that row's sub-menu (which
    carries Open/Resume) -- the primary flow is preserved."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            assert _worktree_list(scr).list_records()
            scr.sel = ("L", 0)
            assert not _worktree_list(scr).wt_sel
            scr._dispatch_key("enter")
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            assert menu._actions[0] in ("Open", "Resume")

    asyncio.run(run())


def test_worktrees_enter_with_single_selection_opens_submenu() -> None:
    """Enter with exactly ONE worktree selected opens that row's sub-menu
    (Open/Resume/…), not the bulk menu -- the operator must not have to deselect
    it first to act on it (#2258 follow-up, request 1)."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            assert _worktree_list(scr).list_records()
            scr.sel = ("L", 0)
            scr._dispatch_key("space")               # select exactly one row
            assert len(_worktree_list(scr).wt_sel) == 1
            scr._dispatch_key("enter")               # -> per-row submenu
            await pilot.pause()
            assert not _maint_menu_open(scr)
            menu = _sub_menu(scr)
            assert menu is not None
            assert menu._actions[0] in ("Open", "Resume")

    asyncio.run(run())


def test_worktrees_enter_with_multi_selection_opens_bulk_menu() -> None:
    """Enter with MORE THAN ONE worktree selected opens the bulk action menu for
    the set, not a per-row submenu."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            cleanable = [i for i, r in enumerate(recs) if _worktree_controls(scr)._cleanable(r)]
            if len(cleanable) < 2:
                return
            _worktree_list(scr).wt_sel.replace({
                recs[cleanable[0]]["selection_id"],
                recs[cleanable[1]]["selection_id"],
            })
            scr.sel = ("L", cleanable[0])
            scr._dispatch_key("enter")               # -> bulk action menu
            await pilot.pause()
            assert not _sub_menu_open(scr)
            menu = _maint_menu(scr)
            assert menu is not None
            assert "Cleanup" in menu._actions

    asyncio.run(run())


def test_worktrees_bulk_menu_routes_to_scoped_cleanup() -> None:
    """Choosing Cleanup in the bulk menu opens the Clean dialog scoped to the
    selected set."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            cleanable = [i for i, r in enumerate(recs) if _worktree_controls(scr)._cleanable(r)]
            if not cleanable:
                return
            scr.sel = ("L", cleanable[0])
            scr._dispatch_key("space")
            _worktree_controls(scr)._open_wt_action_menu()
            await pilot.pause()
            menu = _maint_menu(scr)
            assert menu is not None
            for _ in range(menu._actions.index("Cleanup")):
                await pilot.press("down")
            await pilot.press("enter")            # route to scoped cleanup
            await pilot.pause()
            assert not _maint_menu_open(scr)
            dlg = _scope_dlg(scr)
            assert dlg is not None
            assert "selected" in dlg._dlg["scope"]

    asyncio.run(run())


def test_submenu_offers_finalize_for_convo_unused() -> None:
    """A conversation-only / unused worktree's sub-menu offers Finalize
    (#2258 follow-up, request 3)."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            for bucket in ("conversation", "unused"):
                rec = next(r for r in recs if r["cleanup_bucket"] == bucket)
                scr.sel = ("L", recs.index(rec))
                _worktree_list(scr).wt_sel.replace({rec["selection_id"]})
                _worktree_controls(scr)._open_submenu()
                await pilot.pause()
                menu = _sub_menu(scr)
                assert menu is not None
                assert "Finalize" in menu._actions
                scr.app.pop_screen()
                await pilot.pause()
            # A merged worktree uses the same canonical Finalize path.
            clean = next(r for r in recs if r["cleanup_bucket"] == "clean")
            scr.sel = ("L", recs.index(clean))
            _worktree_list(scr).wt_sel.replace({clean["selection_id"]})
            _worktree_controls(scr)._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            assert "Finalize" in menu._actions

    asyncio.run(run())


def test_bulk_menu_offers_stop_and_finalize() -> None:
    """The bulk action menu offers Stop when any selected worktree has a live
    mux, and Finalize when any is conversation-only / unused (#2258 follow-up,
    requests 2 + 3)."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            convo = next(r for r in recs if r["cleanup_bucket"] == "conversation")
            unused = next(r for r in recs if r["cleanup_bucket"] == "unused")
            active = next(r for r in recs if r["cleanup_bucket"] == "active")
            active["mux_live"] = True             # make it a live session
            _worktree_list(scr).wt_sel.replace({
                convo["selection_id"],
                unused["selection_id"],
                active["selection_id"],
            })
            _worktree_controls(scr)._open_wt_action_menu()
            await pilot.pause()
            menu = _maint_menu(scr)
            assert menu is not None
            assert "Finalize" in menu._actions
            assert "Stop" in menu._actions

    asyncio.run(run())


def test_start_finalize_builds_confirmed_op() -> None:
    """_start_finalize accepts supported rows and builds an
    UNARMED finalize progress run (confirm gate before it executes)."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            convo = next(r for r in recs if r["cleanup_bucket"] == "conversation")
            unused = next(r for r in recs if r["cleanup_bucket"] == "unused")
            clean = next(r for r in recs if r["cleanup_bucket"] == "clean")
            _worktree_controls(scr)._start_finalize([convo, unused, clean])
            assert scr.progress is not None
            assert scr.progress["op"] == "finalize"
            assert scr.progress["verb"] == "Finalize"
            assert scr.progress["armed"] is False        # confirm gate
            assert len(scr.progress["items"]) == 3

    asyncio.run(run())


def test_start_stop_filters_live_and_arms(monkeypatch: pytest.MonkeyPatch) -> None:
    """_start_stop accepts a list, keeps only live-mux rows, and builds an armed
    restart run (#2258 follow-up, request 2 aggregate). Uses mock mode so no
    real session is restarted."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False, mock_mode=True)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            recs[0]["mux_live"] = True
            recs[1]["mux_live"] = False
            _worktree_controls(scr)._start_stop([recs[0], recs[1]])
            assert scr.progress["op"] == "restart"
            assert scr.progress["verb"] == "Stop"
            assert scr.progress["armed"] is True
            assert len(scr.progress["items"]) == 1       # only the live one
            # Nothing live -> no-op, no progress dialog.
            scr.progress = None
            recs[2]["mux_live"] = False
            _worktree_controls(scr)._start_stop([recs[2]])
            assert scr.progress is None

    asyncio.run(run())


def test_worktrees_checkbox_always_shown() -> None:
    """NF5-5 (#88): the per-row checkbox glyph is *always* shown (a
    mouse-discoverable multi-select affordance) -- ``☑`` for selected rows and
    ``☐`` otherwise -- rather than hidden until a multi-select set is held."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            if len(recs) < 2:
                return

            def boxes() -> dict[str, str]:
                out: dict[str, str] = {}
                for v in scr.build_body(118):
                    stop = getattr(v, "stop", None)
                    if stop and stop[0] == "L":
                        c = v.text.plain[0]
                        if c in "☐☑":
                            out[cast(_Record, v.data)["id4"]] = c
                return out

            # Nothing selected -> every row still shows an (empty) checkbox.
            scr.sel = ("L", 0)
            _worktree_list(scr).wt_sel.clear()
            b = boxes()
            assert len(b) == len(recs)
            assert all(c == "☐" for c in b.values())

            # Select one -> that row shows ☑, the rest ☐.
            target = recs[0]["id4"]
            _worktree_list(scr).wt_sel.replace({recs[0]["selection_id"]})
            scr.sel = ("L", 1)
            b = boxes()
            assert b.get(target) == "☑"
            assert all(b[k] == "☐" for k in b if k != target)

            # Multiple selected -> multiple ☑, still with focus on a selected row.
            _worktree_list(scr).wt_sel.replace({
                recs[0]["selection_id"], recs[1]["selection_id"]
            })
            scr.sel = ("L", 0)
            b = boxes()
            assert b.get(recs[0]["id4"]) == "☑"
            assert b.get(recs[1]["id4"]) == "☑"

    asyncio.run(run())


# ---- Phase 3: keyboard-accessible multi-selection (#2258) ----

def _wt_scr(pilot_body: Callable[[PickerScreen], Awaitable[None]]) -> None:
    """Boilerplate: build a fixture-backed Worktrees screen on the local tab and
    hand it to ``pilot_body(scr)`` with focus seeded on the first list row."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            assert _worktree_list(scr).list_records()
            await pilot_body(scr)

    asyncio.run(run())


def test_arrow_moves_focus_and_selection_follows() -> None:
    """P3-1: plain Up/Down move focus AND collapse selection to just the focused
    row (single-select tracks focus)."""
    async def body(scr: PickerScreen) -> None:
        ids = [r["selection_id"] for r in _worktree_list(scr).list_records()]
        scr.sel = ("L", 0)
        _worktree_list(scr)._wt_track_focus()             # seed: focus follows to row 0
        assert _worktree_list(scr).wt_sel == {ids[0]}
        scr._dispatch_key("down")
        assert scr.sel == ("L", 1)
        assert _worktree_list(scr).wt_sel == {ids[1]}     # collapsed to the new focus
        scr._dispatch_key("down")
        assert _worktree_list(scr).wt_sel == {ids[2]}
        scr._dispatch_key("up")
        assert _worktree_list(scr).wt_sel == {ids[1]}

    _wt_scr(body)


def test_arrow_out_of_list_clears_selection() -> None:
    """P3-1: when a plain arrow moves focus off the list, the selection follows
    it to nothing."""
    async def body(scr: PickerScreen) -> None:
        scr.sel = ("L", 0)
        _worktree_list(scr)._wt_track_focus()
        assert _worktree_list(scr).wt_sel
        scr._dispatch_key("up")              # ("L",0) -> ("BTN",0), leaves the list
        assert scr.sel[0] != "L"
        assert not _worktree_list(scr).wt_sel

    _wt_scr(body)


def test_shift_arrow_extends_range_from_anchor() -> None:
    """P3-2: Shift+Down/Up extend a contiguous range from the anchor row set when
    the gesture began."""
    async def body(scr: PickerScreen) -> None:
        ids = [r["selection_id"] for r in _worktree_list(scr).list_records()]
        assert len(ids) >= 4
        scr.sel = ("L", 1)                # anchor seeds here on first shift move
        scr._dispatch_key("shift+down")
        assert scr.sel == ("L", 2)
        assert _worktree_list(scr).wt_sel == {ids[1], ids[2]}
        scr._dispatch_key("shift+down")
        assert _worktree_list(scr).wt_sel == {ids[1], ids[2], ids[3]}
        scr._dispatch_key("shift+up")        # shrink back toward the anchor
        assert scr.sel == ("L", 2)
        assert _worktree_list(scr).wt_sel == {ids[1], ids[2]}

    _wt_scr(body)


def test_shift_arrow_clamps_inside_list() -> None:
    """P3-2: a range gesture never steps focus out of the list."""
    async def body(scr: PickerScreen) -> None:
        n = len(_worktree_list(scr).list_records())
        scr.sel = ("L", n - 1)
        scr._dispatch_key("shift+down")      # already at the bottom
        assert scr.sel == ("L", n - 1)

    _wt_scr(body)


def test_space_is_additive_and_reseats_anchor() -> None:
    """P3-3: Space toggles the focused row independently (does not collapse the
    rest) and re-seats the range anchor there, so a following Shift+arrow
    extends the contiguous range from *that* row (range-replace, dropping the
    earlier non-contiguous add -- the native list model)."""
    async def body(scr: PickerScreen) -> None:
        ids = [r["selection_id"] for r in _worktree_list(scr).list_records()]
        scr.sel = ("L", 0)
        scr._dispatch_key("space")           # additive select row 0
        scr.sel = ("L", 2)
        scr._dispatch_key("space")           # additive select row 2 (row 0 kept)
        assert _worktree_list(scr).wt_sel == {ids[0], ids[2]}
        assert scr.wt_anchor == 2         # Space re-seated the anchor
        scr._dispatch_key("shift+down")      # extend the range from row 2
        assert scr.sel == ("L", 3)
        assert _worktree_list(scr).wt_sel == {ids[2], ids[3]}

    _wt_scr(body)


def test_ctrl_arrow_moves_focus_only() -> None:
    """P3-4: Ctrl+Up/Down move focus without disturbing the selection or the
    range anchor."""
    async def body(scr: PickerScreen) -> None:
        ids = [r["selection_id"] for r in _worktree_list(scr).list_records()]
        scr.sel = ("L", 0)
        scr._dispatch_key("space")           # build a selection at row 0
        scr._dispatch_key("ctrl+down")       # move focus only
        assert scr.sel == ("L", 1)
        assert _worktree_list(scr).wt_sel == {ids[0]}     # selection untouched
        scr._dispatch_key("ctrl+down")
        assert scr.sel == ("L", 2)
        assert _worktree_list(scr).wt_sel == {ids[0]}

    _wt_scr(body)


def test_escape_collapses_selection_before_quit() -> None:
    """P3-5: Esc with >1 selected collapses to the focused row and does NOT open
    the quit-confirm; a second Esc (nothing to collapse) reaches it (#1429)."""
    async def body(scr: PickerScreen) -> None:
        ids = [r["selection_id"] for r in _worktree_list(scr).list_records()]
        scr.sel = ("L", 1)
        scr._dispatch_key("shift+down")
        scr._dispatch_key("shift+down")      # rows 1..3 selected
        assert len(_worktree_list(scr).wt_sel) == 3
        scr._dispatch_key("escape")          # collapse, not quit
        assert not _quit_modal_open(scr)
        assert _worktree_list(scr).wt_sel == {ids[scr.sel[1]]}
        scr._dispatch_key("escape")          # nothing left to collapse -> quit prompt
        assert _quit_modal_open(scr)

    _wt_scr(body)


def test_escape_outside_list_clears_to_nothing() -> None:
    """P3-5: with focus outside the list, Esc collapses a built-up selection to
    nothing (still not a quit)."""
    async def body(scr: PickerScreen) -> None:
        scr.sel = ("L", 1)
        scr._dispatch_key("shift+down")
        scr._dispatch_key("shift+down")
        assert len(_worktree_list(scr).wt_sel) == 3
        scr.sel = ("BTN", 0)              # tabbed away; selection persists
        scr._dispatch_key("escape")
        assert not _quit_modal_open(scr)
        assert not _worktree_list(scr).wt_sel

    _wt_scr(body)


def test_tab_preserves_selection_and_remembers_focus() -> None:
    """P3-6: Tab out of and back into the list keeps the selection and restores
    the last-focused row."""
    async def body(scr: PickerScreen) -> None:
        ids = [r["selection_id"] for r in _worktree_list(scr).list_records()]
        scr.sel = ("L", 2)
        scr._dispatch_key("space")           # select row 2, focus row 2
        # Tab out to another region, then keep tabbing back around to the list.
        seen = set()
        scr._dispatch_key("tab")
        while scr.sel[0] != "L":
            key = tuple(scr.sel)
            assert key not in seen, "Tab cycle did not return to the list"
            seen.add(key)
            scr._dispatch_key("tab")
        assert scr.sel == ("L", 2)        # focus restored
        assert _worktree_list(scr).wt_sel == {ids[2]}     # selection preserved

    _wt_scr(body)


def test_selection_survives_reload_and_focus_rehomes_by_index() -> None:
    """P3-7: after an operation reloads the list, surviving rows stay selected, a
    deleted row drops from the selection, and focus stays at the equivalent
    index (clamped)."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            ids = [r["selection_id"] for r in recs]
            assert len(ids) >= 3
            # Select the first three rows; focus the last of them.
            _worktree_list(scr).wt_sel.replace(set(ids[:3]))
            scr.sel = ("L", 2)
            # Simulate the operation deleting rows[0] (e.g. a Clean removed it):
            # the reloaded source no longer emits that worktree.
            gone = recs[0]["raw"]["id"]
            base = src.load
            src.load = lambda: [r for r in base() if r["raw"]["id"] != gone]
            _worktree_controls(scr)._refresh_after_maint({"recs": [{"machine": "anomalous-potato",
                                                "env": "Win"}]})
            survivors = {r["selection_id"] for r in _worktree_list(scr).list_records()}
            assert ids[0] not in survivors               # deleted row is gone
            assert _worktree_list(scr).wt_sel == {ids[1], ids[2]}         # survivors stay selected
            assert ids[0] not in _worktree_list(scr).wt_sel               # dropped from selection
            assert scr.sel[0] == "L"                      # focus stayed in the list
            assert scr.sel[1] < len(_worktree_list(scr).list_records())   # and at a valid index

    asyncio.run(run())


def test_reconcile_wt_sel_noop_on_empty_reload() -> None:
    """P3-7: while a live reload is momentarily empty, reconcile is a no-op so a
    transient empty frame never clobbers a built-up selection."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            ids = [r["selection_id"] for r in _worktree_list(scr).list_records()]
            _worktree_list(scr).wt_sel.replace(set(ids[:2]))
            scr.data = []                     # nothing loaded yet
            _worktree_list(scr)._reconcile_wt_sel()
            assert _worktree_list(scr).wt_sel == set(ids[:2])  # preserved, not cleared

    asyncio.run(run())


def test_live_reconcile_deferred_until_reload_settles() -> None:
    """P3-7: in live mode the post-op reconcile waits for the touched machine to
    finish reloading -- a 'loading' state leaves the selection untouched, and it
    only drops the deleted row once the machine reports 'ready'."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            ids = [r["selection_id"] for r in recs]
            _worktree_list(scr).wt_sel.replace(set(ids[:3]))
            # Fake a live loader whose reload is still in flight.
            state_holder = {"s": "loading"}
            scr.loader = types.SimpleNamespace(
                state=lambda m, e: state_holder["s"])
            scr._wt_reconcile_after = {("anomalous-potato", "Win")}

            # Still loading -> reconcile is deferred, selection intact.
            _worktree_list(scr)._process_pending_wt_reconcile()
            assert scr._wt_reconcile_after is not None
            assert _worktree_list(scr).wt_sel == set(ids[:3])

            # The reload lands with recs[0] removed and the machine ready.
            gone = recs[0]["raw"]["id"]
            scr.data = [r for r in scr.data if (r.get("raw") or {}).get("id") != gone]
            state_holder["s"] = "ready"
            _worktree_list(scr)._process_pending_wt_reconcile()
            assert scr._wt_reconcile_after is None
            assert ids[0] not in _worktree_list(scr).wt_sel               # deleted row dropped
            assert _worktree_list(scr).wt_sel == {ids[1], ids[2]}         # survivors kept

    asyncio.run(run())


def test_machine_rotate_clears_and_resets_selection() -> None:
    """#2258 follow-up: a machine-tab switch clears the whole selection state;
    if focus was in the table it resets to a single-row selection on the top row
    of the new tab, otherwise it just clears."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)

    def raw(mid: str, code: str) -> _Record:
        return {"id": f"{mid}-{code}", "title": code, "status": "active",
                "started_at": "2026-06-27T17:00:00", "cleanup_bucket": "clean"}

    src = types.SimpleNamespace()
    src.LOCAL = ("anomalous-potato", "Win")
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [
        ("anomalous-potato Win", "anomalous-potato", "Win", True),
        ("emancipation-cube Win", "emancipation-cube", "Win", True),
    ]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: (
        [derive.norm(raw("anomalous-potato-win", "aa00"), "anomalous-potato", "Win")]
        + [derive.norm(raw("emancipation-cube-win", "bb00"), "emancipation-cube", "Win")]
    )

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.t0 = 0                     # all machine tabs ready
            scr.machine_idx = 0            # start on All -> both machines visible
            await pilot.pause()
            both = {r["selection_id"] for r in _worktree_list(scr).list_records()}
            assert len(both) == 2

            # Focus in the table -> rotate resets to a top-row single-select.
            _worktree_list(scr).wt_sel.replace(both)
            scr.wt_anchor = 1
            scr.sel = ("L", 1)
            _worktree_controls(scr)._rotate_machine(1)         # All -> anomalous-potato Win
            recs = _worktree_list(scr).list_records()
            assert scr.sel == ("L", 0)
            assert _worktree_list(scr).wt_sel == {recs[0]["selection_id"]}
            assert scr.wt_anchor == 0

            # Focus outside the table -> rotate just clears the selection.
            _worktree_list(scr).wt_sel.replace({recs[0]["selection_id"]})
            scr.sel = ("BTN", 0)
            _worktree_controls(scr)._rotate_machine(1)         # anomalous-potato Win -> emancipation-cube Win
            assert not _worktree_list(scr).wt_sel
            assert scr.wt_anchor is None

    asyncio.run(run())


def test_worktrees_gutter_always_shows_checkbox() -> None:
    """NF5-5 (#88): the 2-cell checkbox gutter always shows the box glyph (☐/☑)
    at the start of each row, with a 1-space margin, and the columns stay aligned
    whether or not the row is selected (no shift when toggling)."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            if len(recs) < 2:
                return

            def first_l_row() -> str:
                for v in scr.build_body(118):
                    stop = getattr(v, "stop", None)
                    if stop and stop[0] == "L":
                        return v.text.plain
                return ""

            # Unselected: ☐ + margin.
            scr.sel = ("L", 1)
            _worktree_list(scr).wt_sel.clear()
            unsel = first_l_row()
            assert unsel[0] == "☐"
            assert unsel[1] == " "

            # Selected: ☑ + margin, columns unshifted.
            _worktree_list(scr).wt_sel.replace({recs[0]["selection_id"]})
            shown = first_l_row()
            assert shown[0] == "☑"
            assert shown[1] == " "
            assert shown[2:] == unsel[2:]   # identical columns -> no shift

    asyncio.run(run())


def test_ctrl_space_toggles_selection() -> None:
    """#2258 follow-up: Ctrl+Space toggles the focused row just like Space, so
    the toggle works while the operator holds Ctrl to move focus. Textual
    delivers Ctrl+Space as 'ctrl+at'."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            wid = recs[0]["selection_id"]
            scr.sel = ("L", 0)
            _worktree_list(scr).wt_sel.clear()
            scr._dispatch_key("ctrl+at")            # canonical Textual key
            assert wid in _worktree_list(scr).wt_sel
            scr._dispatch_key("ctrl+at")
            assert wid not in _worktree_list(scr).wt_sel
            scr._dispatch_key("ctrl+space")         # alias also accepted
            assert wid in _worktree_list(scr).wt_sel

    asyncio.run(run())


def test_worktrees_row_highlight_states() -> None:
    """#2258 follow-up: the three visual states — green invert (focused AND
    selected), plain invert (focused only), grey background (selected but not
    focused)."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            ids = [r["id4"] for r in recs]
            keys = [r["selection_id"] for r in recs]

            def styles(id4_target: str) -> list[str | Style]:
                for v in scr.build_body(118):
                    stop = getattr(v, "stop", None)
                    if stop and stop[0] == "L" and cast(_Record, v.data)["id4"] == id4_target:
                        return [s.style for s in cast(Text, v.text).spans]
                return []

            # Focused AND selected -> green invert.
            scr.sel = ("L", 0)
            _worktree_list(scr).wt_sel.replace({keys[0]})
            assert "reverse green3" in styles(ids[0])

            # Focused, not selected -> plain (white) invert, not green.
            _worktree_list(scr).wt_sel.clear()
            scr.sel = ("L", 0)
            s0 = styles(ids[0])
            assert "reverse" in s0
            assert "reverse green3" not in s0

            # Selected but focus moved off it -> grey background, no invert.
            _worktree_list(scr).wt_sel.replace({keys[0]})
            scr.sel = ("L", 1)
            s0 = styles(ids[0])
            assert "on grey30" in s0
            assert "reverse" not in s0
            # ...and the now-focused unselected row is a plain invert.
            assert "reverse" in styles(ids[1])

    asyncio.run(run())


def test_configuration_in_pivot_row_via_arrows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ⚙ Configuration entry rides the View pivot row's horizontal ◀▶ nav
    (operator feedback: treat it as part of the same tab-row as the pivots) --
    NOT a separate Tab region or vertical stop."""
    src = _profiles_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()
            scr.update_state = "current"          # no update stop in the way

            # It is NOT in the Tab cycle, and Tab from the pivots skips it.
            assert ("CFG", 0) not in _worktree_controls(scr).region_heads()
            scr.sel = ("V", 0)
            scr._dispatch_key("tab")
            assert scr.sel == ("M", 0)            # Tab -> Machine, not Config

            # From the last left-rail pivot, ◀▶ steps onto Configuration.
            lefts = _worktree_controls(scr)._left_pivots()
            scr.htab = lefts[-1]
            scr.sel = ("V", 0)
            scr._dispatch_key("right")
            assert scr.sel == ("CFG", 0)
            # ◀ steps back onto the pivot row.
            scr._dispatch_key("left")
            assert scr.sel == ("V", 0) and scr.htab == lefts[-1]

            # Up/Down leave Configuration for the row's vertical neighbours.
            scr.sel = ("CFG", 0)
            scr._dispatch_key("down")
            assert scr.sel == ("M", 0)

    asyncio.run(run())


def test_action_row_caption_tracks_focused_button() -> None:
    """The Worktrees action-row caption reflects the focused button, not always
    'creates on' (operator feedback on #1427)."""
    src = _maint_source()

    def caption_for(scr: PickerScreen, code: str) -> str:
        bset = _worktree_controls(scr).button_set()
        idx = bset.index(code)
        row = _worktree_controls(scr).new_worktree_row(118, True, idx)
        return row.plain

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _worktree_list(scr).local_index()
            await pilot.pause()
            assert "creates on" in caption_for(scr, "N")
            assert "cleans" in caption_for(scr, "K")
            assert "synchronizes" in caption_for(scr, "SY")
            # Unfocused row falls back to the New caption.
            assert "creates on" in _worktree_controls(scr).new_worktree_row(118, False, 0).plain

    asyncio.run(run())


def _bridge_source() -> _FixtureSource:
    """Two machines; a bridge-owned worktree lives on the non-local one, for
    the #1424 jump-to-host flow."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    raws_local = [
        {"id": "anomalous-potato-win-1111", "title": "Local wt", "status": "active",
         "started_at": "2026-06-27T17:00:00", "turn_count": 3},
    ]
    raws_bor = [
        {"id": "emancipation-cube-win-bridge-2222", "title": "Bridge wt",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "kind": "bridge", "turn_count": 1},
    ]
    src = _FixtureSource()
    src.LOCAL = ("anomalous-potato", "Win")
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.machines = lambda: [
        ("anomalous-potato Win", "anomalous-potato", "Win", True),
        ("emancipation-cube Win", "emancipation-cube", "Win", True),
    ]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: (
        [derive.norm(w, "anomalous-potato", "Win") for w in raws_local]
        + [derive.norm(w, "emancipation-cube", "Win") for w in raws_bor]
    )
    return src


def test_jump_to_host_offered_only_for_managed(tmp_path: Path) -> None:
    """The submenu offers 'Jump to host' for a bridge/system worktree, not a
    plain session worktree (#1424)."""
    src = _bridge_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.t0 = 0                     # force all machine tabs ready
            scr.show_hidden = True
            scr.machine_idx = 0            # All
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            bi = next(i for i, r in enumerate(recs) if r.get("kind") == "bridge")
            si = next(i for i, r in enumerate(recs) if r.get("kind") == "session")
            scr.sel = ("L", bi)
            _worktree_controls(scr)._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            assert "Jump to host" in menu._actions
            scr.app.pop_screen()
            await pilot.pause()
            scr.sel = ("L", si)
            _worktree_controls(scr)._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            assert "Jump to host" not in menu._actions

    asyncio.run(run())


def test_jump_to_host_switches_machine_and_highlights(tmp_path: Path) -> None:
    """Invoking 'Jump to host' switches to the host machine tab, reveals hidden,
    lands selection on the row by stable id, and never exits the picker
    (#1424)."""
    src = _bridge_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.t0 = 0
            scr.show_hidden = True
            scr.machine_idx = 0            # start on All
            await pilot.pause()
            recs = _worktree_list(scr).list_records()
            bi = next(i for i, r in enumerate(recs) if r.get("kind") == "bridge")
            scr.sel = ("L", bi)
            _worktree_controls(scr)._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            for _ in range(menu._actions.index("Jump to host")):
                await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()
            assert not _sub_menu_open(scr)
            assert scr.machine_idx == _worktree_controls(scr)._machine_index_for("emancipation-cube", "Win")
            assert scr.show_hidden is True
            assert scr.sel[0] == "L"
            landed = _worktree_list(scr).list_records()[scr.sel[1]]
            assert (landed.get("raw") or {}).get("id") == "emancipation-cube-win-bridge-2222"
            assert app.result is None          # internal nav -- never exited

    asyncio.run(run())


def test_jump_to_worktree_unknown_id_is_safe(tmp_path: Path) -> None:
    """A jump to a worktree not in the loaded set is a reported no-op, not a
    crash (guards the #1425 registered-pivot internal action)."""
    src = _bridge_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()
            ok, msg = _worktree_controls(scr)._jump_to_worktree("does-not-exist")
            assert ok is False
            assert "not found" in msg
            # And the internal-action dispatcher reports unknown verbs.
            ok2, msg2 = _worktree_controls(scr)._internal_pivot_action("no-such-verb", {})
            assert ok2 is False
            assert "unknown internal action" in msg2

    asyncio.run(run())


def test_internal_jump_host_prefers_worktree_id_context() -> None:
    """picker-venue-pivots Phase 4: a registered pivot row may keep its
    display-side `worktree` token as a short/beacon id while supplying the
    full tracked worktree id separately as `worktree_id`; `jump-host` must
    prefer that stable id for the actual drill-in."""
    src = _bridge_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.t0 = 0
            scr.show_hidden = True
            scr.machine_idx = 0
            await pilot.pause()
            ok, msg = _worktree_controls(scr)._internal_pivot_action(
                "jump-host",
                {
                    "id": "codespace-row-id",
                    "worktree": "2222",
                    "worktree_id": "emancipation-cube-win-bridge-2222",
                },
            )
            assert ok is True
            assert "jumped to" in msg
            landed = _worktree_list(scr).list_records()[scr.sel[1]]
            assert (landed.get("raw") or {}).get("id") == "emancipation-cube-win-bridge-2222"

    asyncio.run(run())


def test_jump_to_worktree_clears_a_hiding_filter(tmp_path: Path) -> None:
    """PR #2911 review: "Jump to host"/"Jump to caller" must resolve the
    target by stable id against the FULL set, then clear an active "/"
    filter that would otherwise hide it -- not silently fail/land on a
    default just because the destination doesn't match the current query."""
    src = _bridge_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.t0 = 0
            scr.show_hidden = True
            scr.machine_idx = 0            # All
            await pilot.pause()
            # A query matching only "Local wt" -- "Bridge wt" (the jump
            # target) would otherwise be hidden by it.
            scr.list_view.query = "local"
            ok, _msg = _worktree_controls(scr)._jump_to_worktree("emancipation-cube-win-bridge-2222")
            assert ok is True
            assert scr.list_view.query == ""   # the hiding filter was cleared
            assert scr.sel[0] == "L"
            landed = _worktree_list(scr)._wt_visible_records()[scr.sel[1]]
            assert (landed.get("raw") or {}).get("id") == "emancipation-cube-win-bridge-2222"

    asyncio.run(run())


def test_jump_to_worktree_keeps_filter_when_target_already_visible(tmp_path: Path) -> None:
    """PR #2911 review: a jump whose target already matches the active "/"
    filter must NOT clear the operator's query out from under them -- only a
    query that actually HIDES the target justifies clearing it."""
    src = _bridge_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.t0 = 0
            scr.show_hidden = True
            scr.machine_idx = 0            # All
            await pilot.pause()
            # "bridge" matches the jump target itself -- it is already
            # visible under this query, so the query must survive the jump.
            scr.list_view.query = "bridge"
            ok, _msg = _worktree_controls(scr)._jump_to_worktree("emancipation-cube-win-bridge-2222")
            assert ok is True
            assert scr.list_view.query == "bridge"   # untouched
            assert scr.sel[0] == "L"
            landed = _worktree_list(scr)._wt_visible_records()[scr.sel[1]]
            assert (landed.get("raw") or {}).get("id") == "emancipation-cube-win-bridge-2222"

    asyncio.run(run())


def test_open_worktree_cli_exits_with_resume_decision() -> None:
    """#2253: the ``open-cli`` internal action opens the entry's target worktree
    into a CLI session -- it exits the picker with a standard resume decision for
    that worktree id, so __main__ maps it onto the launch/resume path."""
    src = _bridge_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()
            ok, msg = _worktree_controls(scr)._internal_pivot_action(
                "open-cli", {"worktree": "emancipation-cube-win-bridge-2222"})
            assert ok is True
            assert "CLI session" in msg
            await _wait_for_launch_confirmation(pilot)
            # The picker recorded a resume decision for that worktree and exited.
            assert app.result is not None
            assert app.result["action"] == "resume"
            assert app.result["worktree_id"] == "emancipation-cube-win-bridge-2222"
            assert app.result["machine"] == "emancipation-cube"
            assert app.result["env"] == "Win"
            assert app.result["is_local"] is False

    asyncio.run(run())


def test_open_worktree_cli_unknown_id_is_safe() -> None:
    """``open-cli`` on a worktree not in the loaded set is a reported no-op
    (never exits the picker, never crashes)."""
    src = _bridge_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()
            ok, msg = _worktree_controls(scr)._open_worktree_cli("does-not-exist")
            assert ok is False
            assert "not found" in msg
            assert app.result is None      # never exited

    asyncio.run(run())

def test_open_venue_exits_with_open_venue_decision() -> None:
    """picker-venue-pivots Phase 3: the "open-venue" internal action opens a
    remote venue row (a CodeSpace/container) into a Copilot session -- it
    exits the picker with an ``open-venue`` decision naming the provider +
    venue, so __main__ maps it onto ``<provider> copilot <venue>``."""
    src = _bridge_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()
            ok, msg = _worktree_controls(scr)._internal_pivot_action(
                "open-venue",
                {"provider": "agent-codespaces", "id": "my-codespace", "title": "my task"},
            )
            assert ok is True
            assert "my-codespace" in msg
            await _wait_for_launch_confirmation(pilot)
            assert app.result is not None
            assert app.result["action"] == "open-venue"
            assert app.result["provider"] == "agent-codespaces"
            assert app.result["venue"] == "my-codespace"
            assert app.result["title"] == "my task"

    asyncio.run(run())


def test_embody_cli_internal_action_exits_with_resume_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    """Phase 7: the dedicated ``embody-cli`` internal verb runs
    ``agent-dispatch embody --interactive`` and exits into the returned
    worktree's normal resume flow, even before the picker has reloaded a row
    for that fresh worktree."""
    from worktree_manager.production_picker.picker_tui import tasks as tasks_mod

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()

            monkeypatch.setattr(scr, "_run_bg", _sync_run_bg)
            monkeypatch.setattr(
                tasks_mod,
                "_resolve_argv",
                lambda _template, _ctx: ["agent-dispatch", "embody", "t1", "--interactive"],
            )
            monkeypatch.setattr(tasks_mod, "_child_process_env", lambda: {})
            class _Proc:
                returncode = 0

                def communicate(self, timeout: float | None = None) -> tuple[str, str]:
                    return ('{"worktree":"fresh-task-worktree","project":"adopted-project"}', "")

            monkeypatch.setattr(
                subprocess,
                "Popen",
                lambda *args, **kwargs: _Proc(),
            )

            ok, msg = _worktree_controls(scr)._internal_pivot_action(
                "embody-cli",
                {
                    "task_id": "t1",
                    "title": "Fresh task",
                    "machine": src.LOCAL[0],
                    "repo_name": "other-repo",
                },
            )
            assert ok is True
            assert "interactive CLI session" in msg
            await _wait_for_launch_confirmation(pilot)
            assert app.result is not None
            assert app.result["action"] == "resume"
            assert app.result["worktree_id"] == "fresh-task-worktree"
            assert app.result["machine"] == src.LOCAL[0]
            assert app.result["env"] == src.LOCAL[1]
            assert app.result["is_local"] is True
            assert app.result["project"] == "adopted-project"

    asyncio.run(run())


def test_launch_in_new_window_offered_only_for_local_open_or_resume_rows() -> None:
    """"Launch in new window" (Phase 9, #5210; a `LaunchRequest.new_window`
    modifier since the retired `copilot --headed`) rides alongside
    Open/Resume, but ONLY for a local row -- a new window pops on THIS
    machine, meaningless for a remote (SSH) worktree."""
    from worktree_manager.production_picker.picker_tui.engine_worktree_actions import (
        PickerScreenWorktreeActionsMixin as M,
    )

    local_mux_live = {
        "source_kind": "machine-ssh", "is_local": True, "mux_live": True,
        "cleanup_bucket": "wip",
    }
    acts = M._session_action_verbs(local_mux_live)
    assert "Open" in acts
    assert "Launch in new window" in acts

    remote_mux_live = dict(local_mux_live, is_local=False)
    acts = M._session_action_verbs(remote_mux_live)
    assert "Open" in acts
    assert "Launch in new window" not in acts

    local_resumable = {
        "source_kind": "machine-ssh", "is_local": True, "sessionless": False,
        "cleanup_bucket": "unused",
    }
    acts = M._session_action_verbs(local_resumable)
    assert "Resume" in acts
    assert "Launch in new window" in acts

    # A row offering neither Open nor Resume (e.g. reclaimable) never offers
    # "Launch in new window" either -- there's no live-or-resumable session
    # yet to attach a new window to.
    reclaimable = {
        "source_kind": "machine-ssh", "is_local": True,
        "session_lock_live": True,
    }
    acts = M._session_action_verbs(reclaimable)
    assert "Open" not in acts and "Resume" not in acts
    assert "Launch in new window" not in acts


def test_launch_in_new_window_runs_in_background_without_exiting_picker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Selecting "Launch in new window" (Phase 9, #5210) must call
    `_run_launch` in-process with `LaunchRequest.new_window=True` and report
    through ``self.debug`` -- unlike every other Actions-menu verb, it must
    NOT exit the Picker (no ``_decide`` call, ``app.result`` stays unset).
    Reusing `_run_launch` (the same function every other launch decision
    dispatches through, post-exit) is the whole point of Phase 9: "new
    window" is a modifier on the ordinary launch plan, not a parallel
    code path that could skip the mux-daemon registration
    `launch-session.{ps1,sh}` performs."""
    from worktree_manager import __main__ as manager_main
    from worktree_manager.picker_app import LaunchRequest
    from worktree_manager.production_picker import context as picker_context

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()

            monkeypatch.setattr(scr, "_run_bg", _sync_run_bg)
            monkeypatch.setattr(picker_context, "project", lambda: "my-project")
            calls: list[LaunchRequest] = []

            def fake_run_launch(request: LaunchRequest) -> int:
                calls.append(request)
                return 0

            monkeypatch.setattr(manager_main, "_run_launch", fake_run_launch)

            rec = next(
                r for r in _worktree_list(scr).list_records()
                if (r.get("raw") or {}).get("id") == "anomalous-potato-win-20260627-aaaa"
            )
            scr._wt_submenu_dispatch(rec, ("Launch in new window", False, False))
            await _wait_for_launch_confirmation(pilot)

            assert app.result is None  # the Picker was never exited
            assert len(calls) == 1
            request = calls[0]
            assert isinstance(request, LaunchRequest)
            assert request.project == "my-project"
            assert request.worktree_id == "anomalous-potato-win-20260627-aaaa"
            assert request.new_window is True
            assert scr.debug == "Opened in a new window"

    asyncio.run(run())


def test_launch_in_new_window_failure_is_reported_via_debug_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import __main__ as manager_main
    from worktree_manager.picker_app import LaunchRequest
    from worktree_manager.production_picker import context as picker_context

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()

            monkeypatch.setattr(scr, "_run_bg", _sync_run_bg)
            monkeypatch.setattr(picker_context, "project", lambda: "my-project")

            def boom(request: LaunchRequest) -> int:
                print("error: could not open a new window: no visible terminal spawner found")
                return 1

            monkeypatch.setattr(manager_main, "_run_launch", boom)

            rec = next(
                r for r in _worktree_list(scr).list_records()
                if (r.get("raw") or {}).get("id") == "anomalous-potato-win-20260627-aaaa"
            )
            scr._wt_submenu_dispatch(rec, ("Launch in new window", False, False))
            await _wait_for_launch_confirmation(pilot)

            assert app.result is None
            assert "Launch in new window failed" in scr.debug
            assert "no visible terminal spawner found" in scr.debug

    asyncio.run(run())


def test_launch_in_new_window_does_not_leak_stdout_into_the_live_tui(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    """`_run_launch` is CLI-shaped and `print()`s its own errors; unlike
    every other call site (which only runs after the TUI has exited),
    `headed_actions` calls it WHILE the Picker is still rendering, so any
    such output must be captured and surfaced via ``self.debug`` instead of
    reaching the real terminal and corrupting the live render."""
    from worktree_manager import __main__ as manager_main
    from worktree_manager.picker_app import LaunchRequest
    from worktree_manager.production_picker import context as picker_context

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()

            monkeypatch.setattr(scr, "_run_bg", _sync_run_bg)
            monkeypatch.setattr(picker_context, "project", lambda: "my-project")

            def noisy(request: LaunchRequest) -> int:
                print("Creating psmux session: wt-anomalous-potato-win-20260627-aaaa")
                return 0

            monkeypatch.setattr(manager_main, "_run_launch", noisy)

            rec = next(
                r for r in _worktree_list(scr).list_records()
                if (r.get("raw") or {}).get("id") == "anomalous-potato-win-20260627-aaaa"
            )
            scr._wt_submenu_dispatch(rec, ("Launch in new window", False, False))
            await _wait_for_launch_confirmation(pilot)

            assert scr.debug == "Opened in a new window"
            # The captured message never reached the real stdout.
            assert "Creating psmux session" not in capfd.readouterr().out

    asyncio.run(run())


def test_resume_prompt_offered_only_for_local_or_remote_cold_resume_rows() -> None:
    """Live and sessionless Open never offer a Resume prompt."""
    from worktree_manager.production_picker.picker_tui.engine_worktree_actions import (
        PickerScreenWorktreeActionsMixin as M,
    )

    local_mux_live = {
        "source_kind": "machine-ssh", "is_local": True, "mux_live": True,
        "cleanup_bucket": "wip",
    }
    acts = M._session_action_verbs(local_mux_live)
    assert "Open" in acts
    assert "Resume prompt…" not in acts

    remote_mux_live = dict(local_mux_live, is_local=False)
    acts = M._session_action_verbs(remote_mux_live)
    assert "Open" in acts
    assert "Resume prompt…" not in acts

    local_resumable = {
        "source_kind": "machine-ssh", "is_local": True, "sessionless": False,
        "cleanup_bucket": "unused",
    }
    acts = M._session_action_verbs(local_resumable)
    assert "Resume" in acts
    assert "Resume prompt…" not in acts
    assert "Resume prompt…" not in M._session_action_verbs(
        dict(local_resumable, is_local=False))
    assert "Resume prompt…" not in M._session_action_verbs(
        dict(local_resumable, sessionless=True))

    reclaimable = {
        "source_kind": "machine-ssh", "is_local": True,
        "session_lock_live": True,
    }
    acts = M._session_action_verbs(reclaimable)
    assert "Open" not in acts and "Resume" not in acts
    assert "Resume prompt…" not in acts


class _WorktreeListTestAccess(Protocol):
    """The legacy Picker methods driving selection and menus in these tests."""

    def local_index(self) -> int: ...
    def list_records(self) -> list[_Record]: ...
    def _open_submenu(self) -> None: ...
    def _push_wt_submenu(self, rec: _Record) -> None: ...


class _MaintenanceTestAccess(Protocol):
    def cleanup_rows(self) -> list[_Record]: ...
    def maint_records(self) -> list[_Record]: ...
    def _maint_ids(self) -> set[str]: ...
    def _toggle_maint(self, i: int) -> None: ...
    def _toggle_maint_all(self) -> None: ...
    def _open_cleanup(self, ids: set[str] | None = None) -> None: ...
    def _open_sync(self) -> None: ...
    def _open_maint_menu(self) -> None: ...


class _ProfileGridTestAccess(Protocol):
    def cell_locked(self, ti: int, hi: int) -> bool: ...
    def grid_dirty(self) -> bool: ...
    def _toggle_cell(self) -> None: ...
    def _apply_profiles(self) -> None: ...


def test_resume_prompt_seed_carries_through_to_resume_decision() -> None:
    """Selecting "Resume prompt…" opens the lean composer dialog; a typed
    prompt, confirmed, reaches the SAME ordinary resume decision
    ``_resume_decision`` builds for "Resume"/"Open", carried as
    ``options["seed_prompt"]`` -- never a separate code path, and the
    read-only "Messages" viewer remains a distinct, separate affordance."""
    from worktree_manager.production_picker.picker_tui.field_widgets import (
        _AutoExpandTextArea,
    )

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            worktrees: _WorktreeListTestAccess = scr
            await pilot.pause()

            rec = next(
                r for r in worktrees.list_records()
                if (r.get("raw") or {}).get("id") == "anomalous-potato-win-20260627-aaaa"
            )
            rec.update(mux_live=False, sessionless=False)
            worktrees._push_wt_submenu(rec)
            await pilot.pause()

            dlg = _prompt_dlg(scr)
            assert dlg is not None
            assert app.result is None  # the Picker has not exited yet
            dlg.query_one("#q-0", _AutoExpandTextArea).text = "sync, then status"
            dlg.query_one("#q-0", _AutoExpandTextArea).focus()
            await pilot.press("enter")   # the textarea's own accept + advance
            await pilot.press("enter")   # confirm
            await _wait_for_launch_confirmation(pilot)

        assert app.result is not None
        assert app.result["action"] == "resume"
        assert app.result["worktree_id"] == "anomalous-potato-win-20260627-aaaa"
        assert app.result["options"]["seed_prompt"] == "sync, then status"

    asyncio.run(run())


def test_resume_prompt_cancel_leaves_the_picker_open() -> None:
    """Cancel (Esc) on the composer dialog must NOT exit the Picker -- no
    ``_decide`` call, ``app.result`` stays unset, same contract every other
    cancelable Actions-menu dialog already honors."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            worktrees: _WorktreeListTestAccess = scr
            await pilot.pause()

            rec = next(
                r for r in worktrees.list_records()
                if (r.get("raw") or {}).get("id") == "anomalous-potato-win-20260627-aaaa"
            )
            rec.update(mux_live=False, sessionless=False)
            worktrees._push_wt_submenu(rec)
            await pilot.pause()

            assert _prompt_dlg(scr) is not None
            await pilot.press("escape")
            await pilot.pause()

            assert _prompt_dlg(scr) is None
            assert app.result is None

    asyncio.run(run())


def test_resume_prompt_refuses_live_dispatch_but_retains_confirmed_racing_intent() -> None:
    from worktree_manager.production_picker.picker_tui.field_widgets import _AutoExpandTextArea

    async def run() -> None:
        app = PickerApp(_fixture_source(), live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            worktrees: _WorktreeListTestAccess = scr
            await pilot.pause()
            rec = next(r for r in worktrees.list_records()
                       if (r.get("raw") or {}).get("id") == "anomalous-potato-win-20260627-aaaa")
            rec.update(mux_live=True)
            scr._wt_submenu_dispatch(rec, ("Resume prompt…", False, False))
            await pilot.pause()
            assert _prompt_dlg(scr) is None
            assert app.result is None

            rec.update(mux_live=False, sessionless=False)
            worktrees._push_wt_submenu(rec)
            await pilot.pause()
            dlg = _prompt_dlg(scr)
            assert dlg is not None
            dlg.query_one("#q-0", _AutoExpandTextArea).text = "must not run"
            dlg.query_one("#q-0", _AutoExpandTextArea).focus()
            rec["mux_live"] = True
            await pilot.press("enter")
            await pilot.press("enter")
            await _wait_for_launch_confirmation(pilot)
            decision = cast("_Record", app.result)
            assert decision["action"] == "resume"
            assert decision["options"]["seed_prompt"] == "must not run"

    asyncio.run(run())


def test_open_venue_missing_identity_is_safe() -> None:
    """No provider/venue in ctx (a malformed row) is a reported no-op --
    never a crash, never an exit."""

    bridge_source: Callable[[], types.SimpleNamespace] = _bridge_source
    src = bridge_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            internal_action: Callable[[str, _Record], tuple[bool, str]] = scr._internal_pivot_action
            await pilot.pause()
            ok, msg = internal_action("open-venue", {"id": "box-1"})
            assert ok is False
            assert "provider" in msg
            assert app.result is None

    asyncio.run(run())


@pytest.mark.parametrize("resolve_error", [False, True])
def test_embody_cli_internal_action_reports_transaction_failure(
    monkeypatch: pytest.MonkeyPatch, resolve_error: bool,
) -> None:
    import subprocess

    from worktree_manager.production_picker.picker_tui import tasks as tasks_mod

    monkeypatch.setattr(PickerScreen, "_prewarm_machine_key_map", lambda self: None)
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            internal_action: Callable[[str, _Record], tuple[bool, str]] = scr._internal_pivot_action
            await pilot.pause()

            def _sync_run_bg(
                _label: str, work: Callable[[], object],
                done: Callable[[object], None] | None = None, **_kwargs: object,
            ) -> None:
                result = work()
                if done is not None:
                    done(result)

            monkeypatch.setattr(scr, "_run_bg", _sync_run_bg)
            def _resolve(_template: object, _ctx: object) -> list[str]:
                if resolve_error:
                    raise OSError("launcher metadata unreadable")
                return ["agent-dispatch", "embody", "t1", "--interactive"]

            monkeypatch.setattr(tasks_mod, "_resolve_argv", _resolve)
            monkeypatch.setattr(tasks_mod, "_child_process_env", lambda: {})
            class _Proc:
                returncode = 1

                def communicate(self, timeout: float | None = None) -> tuple[str, str]:
                    return ("", "agent-dispatch: task 't1' is 'started'\n")

            monkeypatch.setattr(
                subprocess,
                "Popen",
                lambda *args, **kwargs: _Proc(),
            )

            ok, msg = internal_action(
                "embody-cli",
                {
                    "task_id": "t1",
                    "title": "Busy task",
                    "machine": src.LOCAL[0],
                    "env": src.LOCAL[1],
                    "source_kind": "machine-ssh",
                },
            )
            assert ok is True
            assert "interactive CLI session" in msg
            await _wait_for_launch_confirmation(pilot)
            assert app.result is None
            assert ("launcher metadata unreadable" if resolve_error else "started") in scr.debug

    asyncio.run(run())


def test_embody_cli_internal_action_ssh_dispatches_for_remote_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from worktree_manager.production_picker.picker_tui import data_ssh
    from worktree_manager.production_picker.picker_tui import tasks as tasks_mod

    bridge_source: Callable[[], types.SimpleNamespace] = _bridge_source
    src = bridge_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            internal_action: Callable[[str, _Record], tuple[bool, str]] = scr._internal_pivot_action
            await pilot.pause()

            def _sync_run_bg(
                _label: str, work: Callable[[], object],
                done: Callable[[object], None] | None = None, **_kwargs: object,
            ) -> None:
                result = work()
                if done is not None:
                    done(result)

            monkeypatch.setattr(scr, "_run_bg", _sync_run_bg)
            def _unused_local_resolver(_template: object, _ctx: object) -> list[str]:
                raise OSError("local launcher must not be inspected for a remote action")

            monkeypatch.setattr(tasks_mod, "_resolve_argv", _unused_local_resolver)
            monkeypatch.setattr(tasks_mod, "_child_process_env", lambda: {})
            monkeypatch.setattr(
                data_ssh,
                "_find_source",
                lambda *args, **kwargs: types.SimpleNamespace(
                    source_kind="machine-ssh",
                    local=False,
                    ready=True,
                    alias="emancipation-cube",
                    shell="bash",
                ),
            )
            monkeypatch.setattr(data_ssh, "_remote_arg", lambda _shell, token: str(token))
            monkeypatch.setattr(
                data_ssh,
                "_wrap_remote",
                lambda _shell, alias, inner: [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=5",
                    alias,
                    inner,
                ],
            )
            captured: dict[str, list[str]] = {}

            class _Proc:
                returncode = 0

                def __init__(self, argv: list[str]) -> None:
                    if argv[0] == "ssh":
                        captured["argv"] = list(argv)

                def communicate(self, timeout: float | None = None) -> tuple[str, str]:
                    return ('banner text\r\n{"worktree":"remote-task-worktree","project":"peer-project"}', "")

            def _fake_popen(argv: list[str], **kwargs: object) -> _Proc:
                return _Proc(argv)

            monkeypatch.setattr(subprocess, "Popen", _fake_popen)

            ok, _msg = internal_action(
                "embody-cli",
                {
                    "task_id": "t1",
                    "title": "Remote task",
                    "machine": "emancipation-cube",
                    "env": "Win",
                    "source_kind": "machine-ssh",
                },
            )
            assert ok is True
            await _wait_for_launch_confirmation(pilot)
            assert captured["argv"][:4] == [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
            ]
            assert "ConnectTimeout=5" in captured["argv"]
            assert "emancipation-cube" in captured["argv"]
            assert "agent-dispatch embody t1 --interactive --machine emancipation-cube" in captured["argv"][-1]
            assert app.result is not None
            assert app.result["action"] == "resume"
            assert app.result["worktree_id"] == "remote-task-worktree"
            assert app.result["is_local"] is False
            assert app.result["project"] == "peer-project"

    asyncio.run(run())


def test_task_action_ctx_includes_provider_from_list_cmd() -> None:
    """picker-venue-pivots Phase 3: ``ctx["provider"]`` is the registered
    pivot's own ``list`` argv[0] (e.g. ``"agent-codespaces"``), reused by the
    ``open-venue`` internal action so it never hardcodes a provider list of
    its own."""
    from worktree_manager.production_picker.picker_tui.engine_pivot_actions import (
        PickerScreenPivotActionsMixin,
    )

    class _PivotActions(PickerScreenPivotActionsMixin):
        def _pivot_machine_id(self) -> str:
            return "host"

    inst = _PivotActions.__new__(_PivotActions)
    reg = types.SimpleNamespace(
        id_field="id", title_field="title", worktree_field="worktree",
        placement="left",
        list_cmd=("agent-codespaces", "pool", "--picker-json"),
    )
    rec = {"id": "my-codespace", "title": "my task", "worktree": "3bac"}

    action_ctx: Callable[[types.SimpleNamespace, _Record], _Record] = inst._task_action_ctx
    ctx = action_ctx(reg, rec)

    assert ctx["provider"] == "agent-codespaces"
    assert ctx["id"] == "my-codespace"


def test_jump_to_caller_targets_caller_worktree() -> None:
    """A bridge worktree with a recorded caller offers 'Jump to caller', which
    navigates to the CALLER worktree (not the bridge itself) (#2178)."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    caller_raw = {"id": "anomalous-potato-win-caller-9999", "title": "Caller wt",
                  "status": "active", "started_at": "2026-06-27T17:00:00",
                  "turn_count": 2}
    bridge_raw = {"id": "emancipation-cube-win-bridge-8888", "title": "Bridge wt",
                  "status": "active", "started_at": "2026-06-27T17:00:00",
                  "kind": "bridge", "turn_count": 1,
                  "caller_worktree": "anomalous-potato-win-caller-9999"}
    src = types.SimpleNamespace()
    src.LOCAL = ("anomalous-potato", "Win")
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [
        ("anomalous-potato Win", "anomalous-potato", "Win", True),
        ("emancipation-cube Win", "emancipation-cube", "Win", True),
    ]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: (
        [derive.norm(caller_raw, "anomalous-potato", "Win")]
        + [derive.norm(bridge_raw, "emancipation-cube", "Win")]
    )

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            machine_index: Callable[[str, str], int | None] = scr._machine_index_for
            worktrees: _WorktreeListTestAccess = scr
            scr.t0 = 0
            scr.show_hidden = True
            scr.machine_idx = 0
            await pilot.pause()
            recs = worktrees.list_records()
            bi = next(i for i, r in enumerate(recs) if r.get("kind") == "bridge")
            scr.sel = ("L", bi)
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            # A resolvable caller wins over the own-host fallback.
            assert "Jump to caller" in menu._actions
            assert "Jump to host" not in menu._actions
            for _ in range(menu._actions.index("Jump to caller")):
                await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()
            # Landed on the CALLER worktree (anomalous-potato tab), not the bridge.
            assert scr.machine_idx == machine_index("anomalous-potato", "Win")
            landed = worktrees.list_records()[scr.sel[1]]
            assert (landed.get("raw") or {}).get("id") == "anomalous-potato-win-caller-9999"
            assert app.result is None

    asyncio.run(run())


def test_profiles_hosted_under_configuration() -> None:
    """Profiles is placed under ⚙ Configuration: off the left cycle, in the
    config set; ⚙ Configuration rides the pivot row's ◀▶ nav, so it is NOT a
    vertical stop (#1426)."""
    src = _profiles_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            config_pivots: Callable[[], list[int]] = scr._config_pivots
            left_pivots: Callable[[], list[int]] = scr._left_pivots
            vertical_stops: Callable[[], list[tuple[str, int]]] = scr._v_stops
            await pilot.pause()
            prof = next(i for i, p in enumerate(scr.pivots)
                        if p["kind"] == "profiles")
            assert scr.pivots[prof]["placement"] == "config"
            assert prof in config_pivots()
            assert prof not in left_pivots()
            assert ("CFG", 0) not in vertical_stops()   # rides the pivot row now

    asyncio.run(run())


def test_configuration_menu_opens_profiles() -> None:
    """Configuration immediately enters Profiles with a horizontal section band."""
    src = _profiles_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            activate: Callable[[], None] = scr._activate
            pivot_kind: Callable[[], str] = scr._kind
            tab_bar: Callable[[int, bool], Text] = scr.tab_bar
            await pilot.pause()
            assert pivot_kind() == "worktrees"
            scr.sel = ("CFG", 0)
            activate()
            await pilot.pause()
            assert not _cfg_menu_open(scr)
            assert pivot_kind() == "profiles"
            assert scr.sel == ("M", 0)
            assert "Sections" in tab_bar(118, True).plain
            await pilot.press("enter")
            await pilot.pause()
            assert not _cfg_menu_open(scr)
            assert pivot_kind() == "profiles"
            assert scr.sel[0] in ("PR", "BTN")   # focused the profiles body

    asyncio.run(run())


def _maint_source() -> types.SimpleNamespace:
    """Fixture with one worktree per cleanup bucket + one FF-eligible."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")

    def raw(code: str, bucket: str, ff: bool = False) -> _Record:
        return {"id": f"anomalous-potato-win-{code}", "title": code,
                "status": "active", "started_at": "2026-06-27T17:00:00",
                "cleanup_bucket": bucket, "ff_eligible": ff}

    raws = [
        raw("cl00", "clean"),
        raw("el00", "clean", ff=True),
        raw("un00", "unused"),
        raw("cv00", "conversation"),
        raw("dr00", "dirty"),
        raw("op00", "open-pr"),
        raw("ac00", "active"),
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]
    return src


def test_cleanup_dialog_buckets_and_sync_eligibility() -> None:
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            maintenance_access: _MaintenanceTestAccess = scr
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()

            maintenance_access._open_cleanup()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            opts = {o["label"]: o["ids"] for o in dlg._dlg["opts"]}
            assert len(opts["Merged & finalized"]) == 2   # cl00 + el00
            assert len(opts["Unused"]) == 1               # un00
            assert len(opts["Conversation-only"]) == 1    # cv00
            assert len(opts["All eligible"]) == 4         # clean(2)+unused+convo
            # Unsafe buckets are never offered.
            keys = {w["id4"]: w["selection_id"] for w in maintenance_access.cleanup_rows()}
            for unsafe in ("dr00", "op00", "ac00"):
                assert keys[unsafe] not in opts["All eligible"]
            await pilot.press("escape")
            await pilot.pause()

            maintenance_access._open_sync()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            sopts = {o["label"]: o["ids"] for o in dlg._dlg["opts"]}
            rows = {w["id4"]: w for w in maintenance_access.cleanup_rows()}
            assert sopts["Eligible"] == {
                rows["el00"]["selection_id"]
            }                                               # only the FF-eligible

            # Disposition chips reflect the buckets.
            assert rows["cl00"]["dispo_level"] == "SAFE"
            assert rows["ac00"]["dispo_level"] == "UNSAFE"
            assert rows["op00"]["dispo_level"] == ""      # open PR: healthy

    asyncio.run(run())


def test_bulk_clean_defaults_to_safe_set_selection_stays_conservative() -> None:
    """The bulk Clean button (no selection) pre-checks the full *safe* cleanable
    set -- Merged & finalized + Unused + Conversation-only -- so one Confirm
    sweeps every prunable worktree. An explicit selection stays conservative:
    only the already-merged bucket is pre-checked."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            maintenance_access: _MaintenanceTestAccess = scr
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()

            # Bulk path (ids=None): the safe buckets default ON, so the
            # pre-checked union is the whole safe cleanable set.
            maintenance_access._open_cleanup()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            keys = {w["id4"]: w["selection_id"] for w in maintenance_access.cleanup_rows()}
            on = {o["label"] for o in dlg._dlg["opts"] if o["on"]}
            assert on == {"Merged & finalized", "Unused", "Conversation-only"}
            assert dlg._union() == {
                keys["cl00"], keys["el00"], keys["un00"], keys["cv00"]
            }
            await pilot.press("escape")
            await pilot.pause()

            # Explicit selection: only the already-merged bucket is pre-checked
            # (the operator already hand-picked the scope).
            maintenance_access._open_cleanup(ids={
                keys["cl00"], keys["un00"], keys["cv00"]
            })
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            on2 = {o["label"] for o in dlg._dlg["opts"] if o["on"]}
            assert on2 == {"Merged & finalized"}
            assert dlg._union() == {keys["cl00"]}

    asyncio.run(run())


def test_maintenance_multiselect_and_actions_menu() -> None:
    """Maintenance: Space toggles selection, group/select-all quick-pick, and
    Enter opens the actions menu scoped to the selection (#1345)."""
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            activate: Callable[[], None] = scr._activate
            cleanable: Callable[[_Record], bool] = scr._cleanable
            default_sel: Callable[[], tuple[str, int]] = scr.default_sel
            maintenance_access: _MaintenanceTestAccess = scr
            stops: Callable[[], list[tuple[str, int]]] = scr.stops
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            scr.htab = 1
            scr.sel = default_sel()
            await pilot.pause()

            # New maintenance stops exist: Select-all, group headers, rows.
            kinds = {z for z, _ in stops()}
            assert {"SA", "GH", "C"} <= kinds

            recs = maintenance_access.maint_records()
            assert recs  # grouped, non-empty

            # Space on a focused row toggles just that row.
            crow = next(s for s in stops() if s[0] == "C")
            scr.sel = crow
            maintenance_access._toggle_maint(crow[1])
            assert len(scr.maint_sel) == 1

            # Select-all selects every candidate; again clears.
            maintenance_access._toggle_maint_all()
            assert scr.maint_sel == maintenance_access._maint_ids()
            maintenance_access._toggle_maint_all()
            assert not scr.maint_sel

            # Enter with nothing selected selects the focused row, opens menu.
            # Focus a row that actually has a maintenance action (cleanable) --
            # a non-actionable selection no longer opens an (empty) menu.
            recs = maintenance_access.maint_records()
            ci = next(i for i, r in enumerate(recs) if cleanable(r))
            scr.sel = ("C", ci)
            activate()
            await pilot.pause()
            menu = _maint_menu(scr)
            assert menu is not None
            assert menu._count == 1
            # Only real actions are offered (the Diagnostics mock was removed).
            assert "Diagnostics" not in menu._actions
            assert set(menu._actions) <= {"Sync", "Cleanup"}
            assert "Cleanup" in menu._actions
            # Enter must NOT have produced a launch/resume decision.
            assert app.result is None

            # The menu's Cleanup action opens a scope dialog over the selection.
            acts = menu._actions
            if "Cleanup" in acts:
                for _ in range(acts.index("Cleanup")):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                dlg = _scope_dlg(scr)
                assert dlg is not None
                assert "selected" in dlg._dlg["scope"]

    asyncio.run(run())


def test_maint_menu_no_actionable_selection_does_not_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """A selection with no FF-eligible or cleanable worktree no longer opens an
    (empty) actions menu -- it reports a no-op instead (Diagnostics mock gone)."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            maintenance_access: _MaintenanceTestAccess = scr
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()
            fake = [{"id4": "x1", "ff_eligible": False},
                    {"id4": "x2", "ff_eligible": False}]
            monkeypatch.setattr(scr, "maint_records", lambda: fake)
            monkeypatch.setattr(scr, "_cleanable", lambda rec: False)  # nothing cleanable
            scr.maint_sel = ListSelection({"x1", "x2"})
            maintenance_access._open_maint_menu()
            assert not _maint_menu_open(scr)
            assert "no maintenance action" in scr.debug

    asyncio.run(run())


def test_maintenance_menu_uses_native_optionlist() -> None:
    """Maintenance actions retain native OptionList navigation and palette."""
    from textual.widgets import OptionList

    # MaintMenuScreen: options mirror the actions; description pane present.
    async def run_maint() -> None:
        app = PickerApp(_maint_source(), live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            activate: Callable[[], None] = scr._activate
            cleanable: Callable[[_Record], bool] = scr._cleanable
            maintenance_access: _MaintenanceTestAccess = scr
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()
            recs = maintenance_access.maint_records()
            ci = next(i for i, r in enumerate(recs) if cleanable(r))
            scr.sel = ("C", ci)
            activate()
            await pilot.pause()
            menu = _maint_menu(scr)
            assert menu is not None
            ol = menu.query_one(OptionList)
            assert ol.has_focus
            assert ol.option_count == len(menu._actions)
            assert ol.styles.background == app.screen_stack[0].styles.background

    asyncio.run(run_maint())


def _profiles_source() -> _FixtureSource:
    """Fixture source exposing config-bound axes + profile IO hooks (no SSH)."""
    from collections.abc import Iterable

    from worktree_manager.terminal_profiles import TargetSel, self_diagonal

    src = _fixture_source()
    src.host_cols = lambda: [
        ("Anomalous-Potato·Win", "Anomalous-Potato", "Win"),
        ("Emancipation-Cube·Win", "Emancipation-Cube", "Win"),
    ]
    src.target_envs = lambda: [("Anomalous-Potato", "Win"), ("Emancipation-Cube", "Win")]
    # In-memory column store keyed by (machine, env).
    store: dict[tuple[str, str], set[TargetSel]] = {}
    applied_calls: list[tuple[str, str, bool]] = []

    def load_col(machine: str, env: str) -> set[TargetSel]:
        return set(store.get((machine, env), {self_diagonal(machine, env)}))

    def apply_col(
        machine: str, env: str, sels: Iterable[TargetSel], *, mirror: bool = True,
    ) -> tuple[bool, str]:
        store[(machine, env)] = set(sels)
        applied_calls.append((machine, env, mirror))
        return True, "saved"

    src.load_profile_column = load_col
    src.apply_profile_column = apply_col
    src._store = store
    src._applied_calls = applied_calls
    # The engine resolves the local host from the source LOCAL; align it with a
    # host column so the self-diagonal lock lands on Anomalous-Potato Win.
    src.LOCAL = ("Anomalous-Potato", "Win")
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    return src


def test_profiles_apply_writes_changed_columns() -> None:
    """Toggling a grid cell and Applying runs the per-host progress dialog and
    persists that host's column on close."""
    src = _profiles_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            activate: Callable[[], None] = scr._activate
            active_button: Callable[[], str | None] = scr.active_button
            advance_progress: Callable[[], None] = scr._advance_progress
            grid_access: _ProfileGridTestAccess = scr
            key_progress: Callable[[str], None] = scr._key_progress
            scr.htab = 2
            await pilot.pause()
            # Find a non-locked cell in the Emancipation-Cube column (host index 1) and
            # toggle it on.
            hi = 1
            ti = next(t for t in range(len(scr.targets))
                      if not grid_access.cell_locked(t, hi))
            scr.sel = ("PR", ti)
            scr.pcol = hi
            grid_access._toggle_cell()
            assert grid_access.grid_dirty()
            # Apply via the button -> opens the per-host progress dialog.
            scr.btn_idx = 0
            scr.sel = ("BTN", 0)
            assert active_button() == "PA"
            activate()
            await pilot.pause()
            # Apply now pushes a confirm ModalScreen showing the add/remove diff.
            assert _prof_modal_open(scr)
            dialog = _prof_modal(scr)
            assert dialog is not None
            assert dialog._cf["changed"]
            await pilot.press("enter")         # confirm -> runs the progress
            await pilot.pause()
            assert not _prof_modal_open(scr)
            assert scr.progress is not None
            assert scr.progress["op"] == "profiles"
            # Drive the executor to completion, then close (Enter) to commit.
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not scr.executor.is_done():
                time.sleep(0.02)
            advance_progress()
            assert scr.progress["done"]
            key_progress("enter")
            await pilot.pause()
        # The Emancipation-Cube column was written and is no longer dirty.
        assert any(m == "Emancipation-Cube" for m, _e, _mir in src._applied_calls)
        assert not grid_access.grid_dirty()

    asyncio.run(run())


def test_profiles_apply_confirm_cancel_is_noop() -> None:
    """Esc on the Apply confirm dialog cancels without writing or running."""
    src = _profiles_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            activate: Callable[[], None] = scr._activate
            grid_access: _ProfileGridTestAccess = scr
            scr.htab = 2
            await pilot.pause()
            hi = 1
            ti = next(t for t in range(len(scr.targets))
                      if not grid_access.cell_locked(t, hi))
            scr.sel = ("PR", ti)
            scr.pcol = hi
            grid_access._toggle_cell()
            scr.btn_idx = 0
            scr.sel = ("BTN", 0)
            activate()
            await pilot.pause()
            assert _prof_modal_open(scr)
            # Confirm shows the concrete add/remove diff for the changed host.
            dialog = _prof_modal(scr)
            assert dialog is not None
            added, removed = dialog._cf["diffs"][hi]
            assert added or removed
            await pilot.press("escape")        # cancel
            await pilot.pause()
            assert not _prof_modal_open(scr)
        assert scr.progress is None
        assert src._applied_calls == []        # nothing written
        assert grid_access.grid_dirty()                # edit preserved, not applied

    asyncio.run(run())


def _profiles_source_unavailable() -> _FixtureSource:
    """Profiles fixture where the Emancipation-Cube host column fails to load, as an
    old/unreachable remote does over SSH (#1370)."""
    from worktree_manager.production_picker.picker_tui import profiles_io
    src = _profiles_source()
    from worktree_manager.terminal_profiles import TargetSel

    inner: Callable[[str, str], set[TargetSel]] = src.load_profile_column

    def load_col(machine: str, env: str) -> object:
        if machine == "Emancipation-Cube":
            return profiles_io.UNAVAILABLE
        return inner(machine, env)

    src.load_profile_column = load_col
    return src


def test_profiles_unavailable_column_is_readonly() -> None:
    """A host column that couldn't load is marked read-only: cells show '?',
    toggling is a no-op, and Apply excludes it (#1370)."""
    from worktree_manager.production_picker.picker_tui.engine_profiles_view import ProfilesView

    src = _profiles_source_unavailable()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            grid_access: _ProfileGridTestAccess = scr
            scr.htab = 2
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not scr._prof_loaded:
                await pilot.pause()
            # Emancipation-Cube (host col 1) is unavailable; the local col 0 is not.
            assert 1 in scr._prof_unavailable
            assert 0 not in scr._prof_unavailable
            # Cells in the unavailable column render the "unknown" marker.
            ti = next(t for t in range(len(scr.targets))
                      if not grid_access.cell_locked(t, 1))
            profiles_view = cast(ProfilesView, scr.profiles_view)
            cell_visual: Callable[[int, int, bool], tuple[str, str]] = profiles_view._cell_visual
            ch, _st = cell_visual(ti, 1, grid_access.cell_locked(ti, 1))
            assert ch == "?"
            # Toggling that column is a read-only no-op.
            scr.sel = ("PR", ti)
            scr.pcol = 1
            grid_access._toggle_cell()
            assert not grid_access.grid_dirty()
            # Apply finds nothing to change (the column is excluded).
            grid_access._apply_profiles()
            await pilot.pause()
            assert not _prof_modal_open(scr)
            # The legend keys the agent/shell rows and flags the unavailable col.
            body = "\n".join(v.text.plain for v in scr.build_body(118))
            assert "plain SSH login shell" in body
            assert "remote unavailable" in body

    asyncio.run(run())


@pytest.mark.guard
def test_profiles_view_component_renders_body() -> None:
    """F5 slice 1: the Profiles pivot body is rendered by an encapsulated
    ``ProfilesView`` component, not inlined in ``build_body``. Assert (a) the
    engine exposes a ``profiles_view`` component and the old inline render
    methods are gone; (b) the Profiles pivot's body rows (the ``("PR", i)``
    target stops + the ``("BTN", 0)`` Apply row) are emitted -- i.e. build_body
    routes through the component and it produces the grid."""
    from worktree_manager.production_picker.picker_tui.engine_profiles_view import ProfilesView
    src = _profiles_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.htab = 2                          # Profiles pivot
            await pilot.pause()

            # (a) The component exists; the inline render methods + helpers are
            # gone from the engine and now live on the component (slices 1-2),
            # and the component OWNS the grid-editing state (slice 3), reached
            # through transparent @property shims on the engine.
            assert isinstance(scr.profiles_view, ProfilesView)
            assert not hasattr(scr, "_build_profiles")
            assert not hasattr(scr, "_build_profiles_transposed")
            assert hasattr(scr.profiles_view, "_cell_visual")
            assert hasattr(scr.profiles_view, "toggle_cell")
            # Load/Apply plumbing lives on the component now too (slice 4).
            assert hasattr(scr.profiles_view, "apply")
            assert hasattr(scr.profiles_view, "start_load")
            assert hasattr(scr.profiles_view, "commit_applied")
            assert "_prof_load" in vars(scr.profiles_view)
            assert "_prof_load" not in vars(scr)
            # State is the component's; the engine property shim returns the
            # same object.
            assert scr.grid is scr.profiles_view.grid
            assert scr.host_cols is scr.profiles_view.host_cols
            assert "grid" not in vars(scr)      # not a plain engine attribute
            assert "grid" in vars(scr.profiles_view)

            # (b) build_body routes the Profiles body through the component,
            # which emits the target rows + the Apply button row.
            stops = {getattr(v, "stop", None) for v in scr.build_body(118)}
            assert ("BTN", 0) in stops
            assert any(s and s[0] == "PR" for s in stops)
            assert len(scr.targets) == sum(
                1 for s in stops if s and s[0] == "PR")

    asyncio.run(run())


def test_maintenance_view_component_renders_body() -> None:
    """F5 slice 5a: the Maintenance pivot body is rendered by an encapsulated
    ``MaintenanceView`` component, not inlined in ``build_body``. Assert (a) the
    engine exposes a ``maintenance_view`` component and the old inline render
    helpers are gone from the engine; (b) build_body routes the Maintenance body
    through the component, which emits the select-all / group-header / data-row
    stops and the Cleanup/Sync button row -- with the group sections still
    pinned (the component opens them via ``add(new_section=...)``)."""
    from worktree_manager.production_picker.picker_tui import engine as eng_mod
    from worktree_manager.production_picker.picker_tui.engine_views import MaintenanceView
    src = _maint_source()

    async def render_maintenance() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            default_sel: Callable[[], tuple[str, int]] = scr.default_sel
            maintenance_access: _MaintenanceTestAccess = scr
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            scr.htab = 1                          # Maintenance pivot
            scr.sel = default_sel()
            await pilot.pause()

            # (a) The component exists; the inline row-render helpers moved off
            # the engine onto it (slice 5a), and it now OWNS the selection state
            # + grouping behaviour (slice 5b), reached through a @property /
            # method shim on the engine.
            assert isinstance(scr.maintenance_view, MaintenanceView)
            assert not hasattr(scr, "_maint_selectall_row")
            assert not hasattr(scr, "_maint_header")
            assert not hasattr(scr, "_maint_group_row")
            assert not hasattr(scr, "_maint_row")
            assert hasattr(scr.maintenance_view, "build")
            assert hasattr(scr.maintenance_view, "_selectall_row")
            # Selection state + behaviour live on the component (slice 5b); the
            # engine shim returns the same object, and ``maint_sel`` is not a
            # plain engine attribute.
            assert scr.maint_sel is scr.maintenance_view.maint_sel
            assert "maint_sel" not in vars(scr)
            assert "maint_sel" in vars(scr.maintenance_view)
            assert hasattr(scr.maintenance_view, "maint_groups")
            assert hasattr(scr.maintenance_view, "maint_records")
            assert hasattr(scr.maintenance_view, "_toggle_maint")
            # The engine method shims still resolve for existing call sites.
            view_records: Callable[[], list[_Record]] = scr.maintenance_view.maint_records
            assert maintenance_access.maint_records() == view_records()

            # (b) build_body routes the Maintenance body through the component,
            # which emits the button row + select-all / group-header / data-row
            # stops, with group sections pinned. (The ``_maint_source`` fixture
            # uses non-hex ids that the pseudo-size ``_size_mb`` can't parse --
            # orthogonal to componentization -- so neutralize it just for the
            # render.)
            orig_size = eng_mod._size_mb
            eng_mod._size_mb = lambda w: 0
            try:
                vrows = scr.build_body(118)
            finally:
                eng_mod._size_mb = orig_size
            stops = {getattr(v, "stop", None) for v in vrows}
            assert ("BTN", 0) in stops
            assert ("SA", 0) in stops
            assert any(s and s[0] == "GH" for s in stops)
            assert any(s and s[0] == "C" for s in stops)
            # Group sections survive the extraction: at least one data row is
            # pinned to a section the component opened.
            assert any(
                (stop := v.stop) and stop[0] == "C"
                and getattr(v, "pin_section", None) is not None
                for v in vrows)

    asyncio.run(render_maintenance())


def test_profiles_apply_progress_carries_add_remove_counts() -> None:
    # The progress dict carries the add/remove counts alongside the restart reminder (#1368).
    src = _profiles_source()

    async def verify_profile_apply_counts() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            grid_access: _ProfileGridTestAccess = scr
            scr.htab = 2
            await pilot.pause()
            hi = 1
            ti = next(t for t in range(len(scr.targets))
                      if not grid_access.cell_locked(t, hi))
            scr.sel = ("PR", ti)
            scr.pcol = hi
            grid_access._toggle_cell()
            grid_access._apply_profiles()
            await pilot.pause()
            assert _prof_modal_open(scr)
            await pilot.press("enter")
            await pilot.pause()
            assert scr.progress["op"] == "profiles"
            assert scr.progress["n_add"] + scr.progress["n_rem"] >= 1

    asyncio.run(verify_profile_apply_counts())


def test_profiles_active_row_label_highlighted() -> None:
    """The focused target row label carries the same subtle 'on grey23' shading
    the active host column header uses, so both cursor axes read -- not just the
    cell inversion cursor (#1287)."""
    from rich.text import Text

    from worktree_manager.production_picker.picker_tui.engine_render_types import RenderRow

    src = _profiles_source()

    def _label_shaded(vrow: RenderRow) -> bool:
        # The label occupies the first ~30 cells; look for an 'on grey23' span
        # anchored there (distinct from the 'reverse' cell cursor and from a
        # locked cell's later 'grey50 on grey23').
        text = cast(Text, vrow.text)
        return any("on grey23" in str(sp.style) and sp.start <= 2
                   for sp in text.spans)

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.htab = 2
            await pilot.pause()
            scr.sel = ("PR", 1)
            scr.pcol = 0
            rows = {getattr(v, "stop", None): v for v in scr.build_body(118)}
            assert _label_shaded(rows[("PR", 1)])       # focused row shaded
            assert not _label_shaded(rows[("PR", 0)])   # others are not

    asyncio.run(run())


def test_profiles_grid_cell_restored_on_tab() -> None:
    """Tabbing out of the Profiles grid and back restores the last-focused
    target row and host column, not the top-left default (#1288)."""
    src = _profiles_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.htab = 2
            await pilot.pause()
            scr.sel = ("PR", 1)
            scr.pcol = 1
            scr._dispatch_key("shift+tab")     # grid -> View region
            assert scr.sel[0] != "PR"
            scr._dispatch_key("tab")           # back into the grid
            assert scr.sel == ("PR", 1)     # target row restored
            assert scr.pcol == 1            # host column persisted

    asyncio.run(run())


class _PickerTerminalEntrypoint(Protocol):
    def __call__(self, *, source: object, live: bool) -> _Record | None: ...


@pytest.mark.parametrize("output", ["pipe", "absent", "closed"])
def test_run_tui_picker_redirects_stdout_when_captured(monkeypatch: pytest.MonkeyPatch, output: str) -> None:
    """When stdout is captured (launcher) but stderr is a TTY, Textual must
    render to stderr while the real stdout stays reserved for the plan."""
    import io
    import sys

    import worktree_manager.production_picker.picker_tui as pkg
    from worktree_manager.production_picker.picker_tui import engine as eng

    seen: dict[str, object] = {}

    class _FakeApp:
        def __init__(self, source: object, live: bool = False, mock_mode: bool | None = None) -> None:
            self.result = {"action": "cancel"}

        def run(self) -> None:
            seen["during"] = sys.__stdout__

    class _Pipe(io.StringIO):
        def isatty(self) -> bool:
            return False

    class _Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    pipe = _Pipe()
    tty = _Tty()
    if output == "closed":
        pipe.close()
    original_stdout = None if output == "absent" else pipe
    monkeypatch.setattr(sys, "stdin", tty)
    monkeypatch.setattr(sys, "__stdout__", original_stdout)
    monkeypatch.setattr(sys, "stderr", tty)
    monkeypatch.setattr(eng, "PickerApp", _FakeApp)

    run_tui_picker: _PickerTerminalEntrypoint = pkg.run_tui_picker
    result = run_tui_picker(source=object(), live=False)
    assert result == {"action": "cancel"}
    assert seen["during"] is tty       # Textual rendered to the terminal
    restored_stdout: object = sys.__stdout__
    assert restored_stdout is original_stdout  # restored: fd1 free for the JSON plan


def test_run_tui_picker_no_redirect_in_real_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """In a normal terminal (stdout is a TTY) no redirect happens."""
    import io
    import sys

    import worktree_manager.production_picker.picker_tui as pkg
    from worktree_manager.production_picker.picker_tui import engine as eng

    seen: dict[str, object] = {}

    class _FakeApp:
        def __init__(self, source: object, live: bool = False, mock_mode: bool | None = None) -> None:
            self.result = None

        def run(self) -> None:
            seen["during"] = sys.__stdout__

    class _Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    tty_in, tty_out, tty_err = _Tty(), _Tty(), _Tty()
    monkeypatch.setattr(sys, "stdin", tty_in)
    monkeypatch.setattr(sys, "__stdout__", tty_out)
    monkeypatch.setattr(sys, "stderr", tty_err)
    monkeypatch.setattr(eng, "PickerApp", _FakeApp)

    run_tui_picker: _PickerTerminalEntrypoint = pkg.run_tui_picker
    run_tui_picker(source=object(), live=False)
    assert seen["during"] is tty_out   # unchanged -- Textual uses stdout


def test_run_tui_picker_writes_crash_log(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An unhandled exception in the picker is persisted to a crash log (the
    launcher never captures the picker's stderr, so it would otherwise be lost)
    and re-raised so the terminal + exit code are unchanged."""
    import io
    import sys

    import pytest

    from worktree_manager.production_picker import project_config as cfg
    import worktree_manager.production_picker.picker_tui as pkg
    from worktree_manager.production_picker.picker_tui import engine as eng

    monkeypatch.setattr(cfg, "install_dir", lambda: tmp_path)

    class Boom(RuntimeError):
        pass

    class _FakeApp:
        result = None

        def __init__(self, source: object, live: bool = False, mock_mode: bool | None = None) -> None:
            pass

        def run(self) -> None:
            raise Boom("kaboom during shift+select")

    class _Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", _Tty())
    monkeypatch.setattr(eng, "PickerApp", _FakeApp)

    run_tui_picker: _PickerTerminalEntrypoint = pkg.run_tui_picker
    with pytest.raises(Boom):
        run_tui_picker(source=object(), live=True)

    logs = list((tmp_path / "logs").glob("picker-crash-*.log"))
    assert len(logs) == 1
    text = logs[0].read_text(encoding="utf-8")
    assert "kaboom during shift+select" in text
    assert "Traceback (most recent call last)" in text
    assert "live=True" in text


@pytest.mark.parametrize(
    "stdin",
    [None, io.StringIO(), object(), types.SimpleNamespace(isatty=True)],
)
def test_run_tui_picker_rejects_noninteractive_stdin(monkeypatch: pytest.MonkeyPatch, stdin: object) -> None:
    """A closed or redirected stdin must fail instead of busy-looping on EOF."""
    import sys

    import worktree_manager.production_picker.picker_tui as pkg

    monkeypatch.setattr(sys, "stdin", stdin)

    run_tui_picker: _PickerTerminalEntrypoint = pkg.run_tui_picker
    with pytest.raises(RuntimeError, match="interactive terminal"):
        run_tui_picker(source=object(), live=False)


def test_run_tui_picker_rejects_closed_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    import worktree_manager.production_picker.picker_tui as pkg

    stdin = io.StringIO()
    stdin.close()
    monkeypatch.setattr(sys, "stdin", stdin)

    run_tui_picker: _PickerTerminalEntrypoint = pkg.run_tui_picker
    with pytest.raises(RuntimeError, match="interactive terminal"):
        run_tui_picker(source=object(), live=False)


def test_picker_crash_log_prunes_to_newest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The crash-log writer keeps only the newest 25 logs so they never grow
    unbounded."""
    import worktree_manager.production_picker.picker_tui as pkg

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    # Seed 30 stale crash logs with sortable names.
    for i in range(30):
        (logs_dir / f"picker-crash-2026010{i // 10}-0000{i % 10}0-1.log").write_text(
            "old", encoding="utf-8")
    pkg._prune_crash_logs(logs_dir, keep=25)
    remaining = list(logs_dir.glob("picker-crash-*.log"))
    assert len(remaining) == 25


def test_bucket_sections_key_off_state() -> None:
    """Active = in-session (ACTIVE); Completed = FINAL (any age); Recent = rest."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)

    def rec(raw_state: str, hours: int) -> _Record:
        ts = (derive.NOW - datetime.timedelta(hours=hours)).isoformat()
        return derive.norm(
            {"id": f"x-{raw_state}-{hours}", "status": "active",
             "state": raw_state, "started_at": ts}, "m", "Win")

    wts = [rec("active", 1), rec("completed", 1), rec("completed", 60),
           rec("wip", 2), rec("unused", 3)]
    active, recent, completed = derive.bucket(wts)
    assert [w["state"] for w in active] == ["ACTIVE"]
    # Both completed rows land in Completed regardless of age (1h and 60h).
    # No ``closure`` descriptor here, so ``_state()`` degrades to MERGED
    # rather than trusting a raw FINAL claim -- ``bucket()`` still treats
    # FINAL and MERGED alike as "completed".
    assert sorted(w["state"] for w in completed) == ["MERGED", "MERGED"]
    # Recent is whatever is neither in-session nor final.
    assert sorted(w["state"] for w in recent) == ["UNUSED", "WIP"]


def test_bucket_recent_sorts_by_last_resumed_not_creation_age() -> None:
    """#3307 Phase 3: Recent orders by most-recently-used
    (``last_resumed_at``), not by ``started_at``/creation age. A worktree
    created weeks ago but resumed an hour ago must sort ABOVE one created
    yesterday and never resumed since."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    old_created_recently_used = derive.norm(
        {"id": "x-old-created", "status": "active", "state": "wip",
         "started_at": "2026-05-01T09:00:00",
         "last_resumed_at": "2026-06-27T17:00:00"},
        "m", "Win")
    new_created_never_resumed = derive.norm(
        {"id": "x-new-created", "status": "active", "state": "unused",
         "started_at": "2026-06-26T17:00:00"},
        "m", "Win")
    _active, recent, _completed = derive.bucket(
        [new_created_never_resumed, old_created_recently_used])
    assert [w["id"] for w in recent] == ["x-old-created", "x-new-created"]


def test_bucket_recent_falls_back_to_started_at_when_never_resumed() -> None:
    """No ``last_resumed_at`` at all (never resumed since creation) falls
    back to ``started_at``, same as the pre-Phase-3 behavior -- so two
    never-resumed rows still sort newest-created-first."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    older = derive.norm(
        {"id": "x-older", "status": "active", "state": "wip",
         "started_at": "2026-06-25T09:00:00"}, "m", "Win")
    newer = derive.norm(
        {"id": "x-newer", "status": "active", "state": "wip",
         "started_at": "2026-06-26T09:00:00"}, "m", "Win")
    _active, recent, _completed = derive.bucket([older, newer])
    assert [w["id"] for w in recent] == ["x-newer", "x-older"]


def test_sessionless_flag_only_when_count_known_zero() -> None:
    """#1026: sessionless is flagged only when session_count is present and 0,
    with no turns / mux ownership and not a managed kind."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)

    def n(**extra: object) -> _Record:
        base: _Record = {"id": "anomalous-potato-win-zzzz", "status": "active",
                "state": "wip", "started_at": "2026-06-27T17:00:00"}
        base.update(extra)
        return derive.norm(base, "m", "Win")

    assert n(session_count=0)["sessionless"] is True            # the orphan
    assert n(session_count=2)["sessionless"] is False           # owned
    assert n()["sessionless"] is False                          # unknown (absent)
    assert n(session_count=0, turn_count=3)["sessionless"] is False   # had turns
    assert n(session_count=0, mux_attached=True)["sessionless"] is False
    assert n(session_count=0, kind="bridge")["sessionless"] is False  # managed


def test_sess_turns_combines_session_count_and_turn_count() -> None:
    """#3307 Phase 6, renamed LENGTH (operator feedback 2026-09-29): the
    combined column renders "<session_count>s <turn_count>t", falling back
    to "-" for the session half when ``session_count`` is absent (a
    fixture or a too-old remote) rather than fabricating a count -- the
    turn half always renders. Unit-suffixed so it never reads ambiguously
    like a date (the prior "N/M" form's exact complaint)."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)

    def n(**extra: object) -> _Record:
        base: _Record = {"id": "anomalous-potato-win-zzzz", "status": "active",
                "state": "wip", "started_at": "2026-06-27T17:00:00"}
        base.update(extra)
        return derive.norm(base, "m", "Win")

    assert n(session_count=3, turn_count=47)["sess_turns"] == "3s 47t"
    assert n(session_count=0, turn_count=0)["sess_turns"] == "0s 0t"
    assert n(turn_count=5)["sess_turns"] == "-s 5t"          # count unknown
    assert n()["sess_turns"] == "-s 0t"                      # neither known


def test_pair_marker_names_this_rows_own_role() -> None:
    """#3307 follow-up: the citadel pair marker names THIS row's own
    pair_role inline (e.g. "⚭knowledge Title") rather than a bare icon --
    naming the SIBLING's repo needs a cross-project lookup not yet built
    (tracked separately). Falls back to a bare icon + space if pair_role is
    somehow absent despite a pair_id (defensive, shouldn't happen)."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)

    def n(**extra: object) -> _Record:
        base: _Record = {"id": "anomalous-potato-win-zzzz", "status": "active",
                "state": "wip", "started_at": "2026-06-27T17:00:00",
                "title": "Implement Retry Logic"}
        base.update(extra)
        return derive.norm(base, "m", "Win")

    assert n(pair_id="p1", pair_role="knowledge")["title"] == (
        "⚭knowledge Implement Retry Logic")
    assert n(pair_id="p1", pair_role="harness")["title"] == (
        "⚭harness Implement Retry Logic")
    assert n(pair_id="p1")["title"] == "⚭ Implement Retry Logic"
    assert n()["title"] == "Implement Retry Logic"


def _sessionless_source() -> types.SimpleNamespace:
    """One normal (owned) worktree + one sessionless orphan (session_count 0)."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        {"id": "anomalous-potato-win-owned", "title": "Owned wip",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "turn_count": 4, "state": "wip", "session_count": 1},
        {"id": "anomalous-potato-win-orph", "title": "Orphan wip",
         "status": "active", "started_at": "2026-06-27T16:00:00",
         "turn_count": 0, "state": "wip", "session_count": 0,
         "pr": {"number": 99, "state": "open"}},
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]
    return src


def test_picker_buckets_sessionless_into_unowned() -> None:
    """#1026: a worktree with no owning session lands in a distinct 'Unowned'
    section (not Recent), and its sub-menu omits Resume."""
    src = _sessionless_source()

    async def run() -> None:
        from worktree_manager.production_picker.picker_tui.engine_render_types import ColumnSpec

        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            current_list: Callable[[], tuple[list[ColumnSpec], list[tuple[str, list[_Record]]]]] = scr.current_list
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()
            _cols, sections = current_list()
            labels = [lbl for lbl, _rows in sections]
            unowned = next(rows for lbl, rows in sections if lbl.startswith("Unowned"))
            recent = next(rows for lbl, rows in sections if lbl == "Recent")
            assert any(lbl.startswith("Unowned") for lbl in labels)
            assert [w["id4"] for w in unowned] == ["orph"[-4:]]
            assert all(not w.get("sessionless") for w in recent)
            # Select the orphan and open its sub-menu -> no Resume offered.
            recs = worktrees.list_records()
            oi = next(i for i, w in enumerate(recs) if w.get("sessionless"))
            scr.sel = ("L", oi)
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            assert "Resume" not in menu._actions
            assert "Open" in menu._actions

    asyncio.run(run())

def test_reconcile_prs_counts_terminal_transitions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Group C compatibility wrapper reads the batch summary's PR count."""
    from worktree_manager.production_picker.picker_tui import data_local

    monkeypatch.setattr(
        data_local,
        "reconcile_local_batch",
        lambda **_kwargs: type(
            "Batch",
            (),
            {"summary": {"pr_terminal_count": 1}},
        )(),
    )

    assert data_local.reconcile_prs() == 1


def test_reconcile_local_batch_uses_group_c_engine_call(monkeypatch: pytest.MonkeyPatch) -> None:
    from worktree_manager.production_picker import context, engine_group_c
    from worktree_manager.production_picker.picker_tui import data_local

    batch = types.SimpleNamespace(rows=[], summary={"record_count": 1})
    seen: list[str] = []

    def reconcile(project: str, **_kwargs: object) -> types.SimpleNamespace:
        seen.append(project)
        return batch

    monkeypatch.setattr(context, "project", lambda: "example")
    monkeypatch.setattr(
        engine_group_c,
        "picker_reconcile_local",
        reconcile,
    )

    assert data_local.reconcile_local_batch() is batch
    assert seen == ["example"]


def test_picker_setup_does_not_spawn_legacy_reconcile_hooks() -> None:
    """Phase 3d Step 6 folds local reconcile into the classify load itself."""
    src = _fixture_source()
    calls = {"reconcile": 0, "bound": 0, "load": 0}
    orig_load = src.load

    def load2() -> list[_Record]:
        calls["load"] += 1
        return orig_load()

    src.load = load2
    src.reconcile_local_batch = lambda: calls.__setitem__("reconcile", calls["reconcile"] + 1)

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and scr._setup_applied_epoch == 0:
                await pilot.pause()
            assert scr._bound_live_reconciled is True
            assert calls == {"reconcile": 0, "bound": 0, "load": 1}

    asyncio.run(run())


def test_maybe_repoll_gating(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1421: _maybe_repoll fires once per interval, and is suppressed on the
    Profiles tab, during a progress dialog, and when POLL_SECS <= 0."""
    from worktree_manager.production_picker.picker_tui import engine as eng

    class FakeLoader:
        def __init__(self) -> None:
            self.polls = 0

        def repoll_silent(self, keys: set[tuple[str, str]] | None = None) -> int:
            self.polls += 1
            return 0

    loader = FakeLoader()

    def fresh_obj() -> types.SimpleNamespace:
        obj = types.SimpleNamespace(
            loader=loader, progress=None, htab=0,
            pivots=[{"kind": "worktrees"}, {"kind": "maintenance"}, {"kind": "profiles"}],
            _last_poll=time.monotonic() - 1000,
            _poll_keys=lambda: {("m", "Win")})
        # Dispatch is keyed off pivot *kind* now, not the raw htab index.
        obj._kind = lambda idx=None: obj.pivots[obj.htab if idx is None else idx]["kind"]
        return obj

    monkeypatch.setattr(eng, "POLL_SECS", 45.0)
    obj = fresh_obj()
    maybe_repoll = cast(Callable[[types.SimpleNamespace], None], eng.PickerScreen._maybe_repoll)

    maybe_repoll(obj)
    assert loader.polls == 1                 # due -> fires
    maybe_repoll(obj)
    assert loader.polls == 1                 # within interval -> no-op

    obj._last_poll = time.monotonic() - 1000
    obj.htab = 2                             # Profiles tab -> suppressed
    maybe_repoll(obj)
    assert loader.polls == 1

    obj.htab = 0
    obj.progress = {"done": False}           # dialog up -> suppressed
    maybe_repoll(obj)
    assert loader.polls == 1

    obj.progress = None
    monkeypatch.setattr(eng, "POLL_SECS", 0.0)   # disabled
    maybe_repoll(obj)
    assert loader.polls == 1


def test_bucket_fallback_no_classify_finalized_is_clean_not_wip() -> None:
    """An old remote (no --classify -> no state) must not show FINAL + unmerged."""
    # status finalized, no git classification -> no closure descriptor either,
    # so state degrades to MERGED (never FINAL). cleanup_bucket is independent
    # of state and still reads clean/SAFE.
    w = derive.norm(
        {"id": "emancipation-cube-wsl-1234", "status": "finalized",
         "started_at": "2026-06-25T10:00:00"}, "Emancipation-Cube", "WSL")
    assert w["state"] == "MERGED"
    assert w["cleanup_bucket"] == "clean"          # not 'wip'/'unmerged'
    assert derive.BUCKET_DISPO[w["cleanup_bucket"]] == "SAFE"

    # status active, no classification, no PR -> unknown (neutral, not unmerged).
    w2 = derive.norm(
        {"id": "emancipation-cube-wsl-5678", "status": "active",
         "started_at": "2026-06-25T10:00:00"}, "Emancipation-Cube", "WSL")
    assert w2["cleanup_bucket"] == "unknown"
    assert derive.BUCKET_DISPO[w2["cleanup_bucket"]] == ""   # no chip


def test_held_claims_buckets_have_disposition_chips() -> None:
    # The held-claims/held-claims-cross-machine cleanup buckets emitted by
    # agent-worktrees' prune.cleanup_disposition must each have their own
    # disposition-chip entry here -- a held-claims-blocked worktree must
    # never render with no chip at all, and the cross-machine variant needs
    # its own reason naming the claim's target as remote.
    assert derive.BUCKET_DISPO["held-claims"] == "REVIEW"
    assert derive.BUCKET_DISPO["held-claims-cross-machine"] == "REVIEW"
    assert derive.BUCKET_REASON["held-claims-cross-machine"] != (
        derive.BUCKET_REASON["held-claims"])
    w = derive.norm(
        {"id": "wt-xm", "status": "finalized", "cleanup_bucket": "held-claims-cross-machine",
         "started_at": "2026-06-25T10:00:00"}, "machine", "WSL")
    assert w["cleanup_bucket"] == "held-claims-cross-machine"


def test_tui_renders_local_worktrees() -> None:
    src = _fixture_source(active_lock=True)

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            await _wait_for_initial_setup(pilot, scr)
            for _ in range(20):
                if "ACTIVE" in pcap.screen_to_text(scr):
                    break
                await pilot.pause(0.05)
            out = pcap.screen_to_text(scr)
            assert "Worktree Manager" in out
            # Canonical state vocabulary (test-chamber #1290).
            assert "ACTIVE" in out
            assert "UNUSED" in out
            # "Done work" is COMPLETED with no closure descriptor in this
            # fixture, so ``_state()`` degrades to MERGED rather than
            # trusting a raw FINAL claim.
            assert "MERGED" in out
            # Real machine identity from the source.
            assert "anomalous-potato" in out

    asyncio.run(run())


def test_topbar_repo_branch_are_data_backed() -> None:
    """The top bar's repo + default-branch segments come from the data source
    (config), not a hardcoded ``test-chamber`` / ``master``."""
    src = _fixture_source()
    src.REPO = "copilot-extensions"
    src.BRANCH = "main"

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:  # noqa: F841
            scr = app.query_one(PickerScreen)
            for _ in range(20):
                if "copilot-extensions" in pcap.screen_to_text(scr):
                    break
                await pilot.pause(0.05)
            out = pcap.screen_to_text(scr)
            assert "copilot-extensions" in out
            assert "main" in out
            # The old hardcoded values must not leak in.
            assert "test-chamber" not in out
            assert "master" not in out

    asyncio.run(run())


def test_topbar_drops_repo_branch_when_source_omits_them() -> None:
    """A source without REPO/BRANCH (e.g. a bare fixture) renders no repo or
    branch segment rather than a fabricated one."""
    src = _fixture_source()  # SimpleNamespace -> no REPO/BRANCH attrs

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:  # noqa: F841
            scr = app.query_one(PickerScreen)
            out = pcap.screen_to_text(scr)
            assert "Worktree Manager" in out
            assert "test-chamber" not in out

    asyncio.run(run())


class _FakeLoader:
    """In-memory loader matching the engine's live contract (no SSH)."""

    def __init__(self, records_by_key: dict[tuple[str, str], list[_Record]], states: dict[tuple[str, str], str]) -> None:
        self._records = records_by_key
        self._states = states

    def start(self) -> None:
        pass

    def state(self, machine: str, env: str) -> str:
        return self._states.get((machine, env), "loading")

    def records(self) -> list[_Record]:
        out = []
        for key, recs in self._records.items():
            if self._states.get(key) == "ready":
                out.extend(recs)
        return out

    def counts(self) -> tuple[int, int, int]:
        vals = list(self._states.values())
        return (
            sum(1 for v in vals if v == "ready"),
            sum(1 for v in vals if v == "loading"),
            sum(1 for v in vals if v == "failed"),
        )

    def error(self, machine: str, env: str) -> str | None:
        return None


def _live_fixture_source() -> types.SimpleNamespace:
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("Anomalous-Potato", "Win")
    remote = ("Emancipation-Cube", "Win")
    local_raw = {"id": "anomalous-potato-win-20260627-aaaa", "title": "Local wip",
                 "status": "active", "started_at": "2026-06-27T17:00:00",
                 "turn_count": 4, "state": "wip"}
    remote_raw = {"id": "emancipation-cube-win-20260627-bbbb", "title": "Remote work",
                  "status": "active", "started_at": "2026-06-27T16:30:00",
                  "turn_count": 2, "state": "wip"}
    records_by_key = {
        local: [derive.norm(local_raw, *local)],
        remote: [derive.norm(remote_raw, *remote)],
    }
    states = {local: "ready", remote: "ready",
              ("Mantis-Counter", "Linux"): "loading"}

    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [
        ("Anomalous-Potato Win", "Anomalous-Potato", "Win", True),
        ("Emancipation-Cube Win", "Emancipation-Cube", "Win", True),
        ("Mantis-Counter Linux", "Mantis-Counter", "Linux", True),
    ]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: []
    src.make_loader = lambda: _FakeLoader(records_by_key, states)
    return src


def test_tui_live_multi_machine() -> None:
    src = _live_fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=True)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            # Switch to the "All" tab so every ready machine interleaves.
            scr.machine_idx = 0
            # Live mode now paints a chrome-only first frame, then starts the
            # background loader after that refresh boundary.
            await pilot.pause()
            await pilot.pause()
            for _ in range(20):
                scr._tick()
                await pilot.pause()
                scr.machine_idx = 0
                out = pcap.screen_to_text(scr)
                if "Local wip" in out and "Remote work" in out:
                    break
            scr.machine_idx = 0
            scr.refresh()
            await pilot.pause()
            out = pcap.screen_to_text(scr)
            assert "Worktree Manager" in out
            # Both ready machines' worktrees stream into the All view.
            assert "Local wip" in out
            assert "Remote work" in out

    asyncio.run(run())


def test_live_loader_classify_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """A remote that rejects --classify is retried without it (older remotes)."""
    import json

    from worktree_manager.production_picker.picker_tui import data_ssh

    calls: list[list[str]] = []

    class _Proc:
        def __init__(self, rc: int, stdout: str = "", stderr: str = "") -> None:
            self.returncode = rc
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(argv: list[str], timeout: float) -> _Proc:
        calls.append(list(argv))
        joined = " ".join(argv)
        if "--classify" in joined:
            return _Proc(2, stderr="error: unrecognized arguments: --classify")
        return _Proc(0, stdout=json.dumps({
            "ok": True, "contract_version": 1, "worktrees": [],
            "projection": {
                "schema_version": 1, "quality": "current", "generation": "a" * 32,
                "revision": 1, "observed_at": 1, "roster_count": 0, "selected_count": 0,
            },
        }))

    class _RemoteSourceFactory(Protocol):
        def __call__(
            self, machine: str, env: str, argv: list[str], /, *, ready: bool,
        ) -> data_ssh.Source: ...

    monkeypatch.setattr(data_ssh, "_run", fake_run)
    remote_source: _RemoteSourceFactory = data_ssh.Source
    src = remote_source(
        "Emancipation-Cube", "Win",
        ["ssh", "emancipation-cube", "pwsh -NoProfile -Command 'p list --json "
         "--current --classify --mux-details --include-other-platforms'"],
        ready=True,
    )
    recs = data_ssh._fetch(src)
    assert recs == []
    assert len(calls) == 2
    assert "--classify" in " ".join(calls[0])
    assert "--classify" not in " ".join(calls[1])
    assert "--current" in " ".join(calls[1])
    assert src.use_classify is False


def test_resume_decision_exits_with_worktree() -> None:
    """Enter on a worktree row opens the sub-menu; Open then resumes (#1343)."""
    from textual.widgets import OptionList

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            activate: Callable[[], None] = scr._activate
            worktrees: _WorktreeListTestAccess = scr
            await pilot.pause()
            scr.machine_idx = worktrees.local_index()
            scr.real_ops = True
            scr.sel = ("L", 0)
            activate()                 # opens the sub-menu, no exit
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            # Stack presence does not guarantee focus or that liveness has
            # finished rebuilding the options.
            async def wait_for_actions(screen: SubMenuScreen) -> None:
                while screen._loading or not isinstance(screen.focused, OptionList):
                    await pilot.pause(0.01)

            await asyncio.wait_for(wait_for_actions(menu), timeout=10)
            assert menu._actions[0] == "Open"
            await pilot.press("enter")      # default-focused Open -> resume
            await _wait_for_picker_result(app, pilot)
        assert app.result is not None
        assert app.result["action"] == "resume"
        assert app.result["worktree_id"]  # real id carried from raw record
        assert app.result["is_local"] is True

    asyncio.run(run())


def test_resume_decision_canonicalizes_an_aliased_local_row() -> None:
    """Regression: ``_resume_decision`` is the primary "resume an
    already-loaded row" path (``_decide(self._resume_decision(row))``,
    distinct from the synthetic fallback the embodied-task path uses). It
    must use ``self.src.is_local`` the same way, not a naive
    ``(m, e) == self.src.LOCAL`` tuple comparison: a row whose ``machine``
    field is this host's canonical ``machines.yaml`` alias (rather than its
    raw OS hostname) must still resolve ``is_local: True`` here, or
    ``__main__._remote_machine_env`` sends an ordinary resume through the
    remote/SSH launch path for a worktree that is actually local."""
    from worktree_manager.production_picker.picker_tui import engine_maintenance_actions as ema

    class _Screen(ema.PickerScreenMaintenanceActionsMixin):
        src: types.SimpleNamespace

    screen = _Screen()
    screen.src = types.SimpleNamespace(
        LOCAL=("raw-os-hostname", "Win"),
        is_local=lambda m, e: m == "configured-alias" and e == "Win",
    )
    rec = {
        "raw": {"id": "configured-alias-win-20260627-aaaa"},
        "machine": "configured-alias",
        "env": "Win",
        "id4": "aaaa",
        "title": "Aliased local row",
    }

    resume_decision: Callable[[_Record], _Record] = screen._resume_decision
    decision = resume_decision(rec)

    assert decision["is_local"] is True


def test_open_submenu_no_mux_toggle() -> None:
    """No Mux is an arrow-reachable toggle ROW at the bottom of the verb list
    (#88 NF1 fix): ↓ onto it, Space flips it, ↑ back to Open, Enter -> the resume
    decision carries no_mux. No Tab, no separate checkbox (#1343)."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            scr.real_ops = True
            scr.sel = ("L", 0)
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            assert "Open" in menu._actions
            assert menu._nomux_index is not None
            # Arrow down onto the No Mux row and Space-toggle it (reachable by
            # arrows alone -- the bug this replaced needed an unreachable Tab).
            for _ in range(menu._nomux_index):
                await pilot.press("down")
            await pilot.press("space")
            await pilot.pause()
            assert menu.no_mux is True
            # Arrow back up to Open and launch.
            for _ in range(menu._nomux_index):
                await pilot.press("up")
            await pilot.press("enter")
            await _wait_for_picker_result(app, pilot)
        assert app.result["action"] == "resume"
        assert app.result["options"]["no_mux"] is True

    asyncio.run(run())


def _verb_fixture_source() -> types.SimpleNamespace:
    """Local source with an ACTIVE (live-mux), a STOPPED (history, no mux), and
    a SESSIONLESS worktree -- for the state-driven submenu verb tests."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        # Live mux -> Open (+ Stop).
        {"id": "anomalous-potato-win-20260627-live", "title": "Live session",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "turn_count": 4, "state": "wip", "session_count": 1,
         "mux_session": True, "mux_attached": True, "mux_clients": 1},
        # Prior session, no live mux -> Resume (no Stop).
        {"id": "anomalous-potato-win-20260627-stop", "title": "Stopped session",
         "status": "active", "started_at": "2026-06-27T16:00:00",
         "turn_count": 3, "state": "wip", "session_count": 1},
        # No session ever -> Open only (cold), no Resume/Stop.
        {"id": "anomalous-potato-win-20260627-none", "title": "Never opened",
         "status": "active", "started_at": "2026-06-27T15:00:00",
         "turn_count": 0, "state": "unused", "session_count": 0},
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]
    return src


def test_submenu_verbs_track_session_liveness() -> None:
    """Active (live mux) -> Open + Stop; stopped -> Resume, no Stop; sessionless
    -> Open only. The primary verb and the presence of Stop follow ``mux_live``
    (#1343)."""
    src = _verb_fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()
            recs = worktrees.list_records()
            by_id4 = {w["id4"]: i for i, w in enumerate(recs)}

            scr.sel = ("L", by_id4["live"])
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            acts = menu._actions
            assert acts[0] == "Open"
            assert "Resume" not in acts
            assert "Stop" in acts
            scr.app.pop_screen()
            await pilot.pause()

            scr.sel = ("L", by_id4["stop"])
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            acts = menu._actions
            assert acts[0] == "Resume"
            assert "Open" not in acts
            assert "Stop" not in acts     # nothing live to stop
            scr.app.pop_screen()
            await pilot.pause()

            scr.sel = ("L", by_id4["none"])
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            acts = menu._actions
            assert acts[0] == "Open"      # cold start
            assert "Resume" not in acts
            assert "Stop" not in acts

    asyncio.run(run())


def test_submenu_nomux_offered_for_resume_and_open() -> None:
    """No-Mux rides the primary launch verb -- Open OR Resume (#4043) -- so the
    toggle row is offered for a stopped worktree's Resume, not just Open. A menu
    with no launch verb (or only Bare resume, which implies a mux-in-HOME) does
    not carry it. Construction-only, so it is deterministic (no pilot)."""
    from worktree_manager.production_picker.picker_tui.engine import SubMenuScreen

    rec = {"raw": {"id": "wtX"}, "id4": "wtX", "title": "t"}
    # Open present -> offered (unchanged behaviour).
    assert SubMenuScreen(rec, ["Open", "Messages"])._has_nomux is True
    # Resume present -> now offered (the #4043 fix), appended after the verbs.
    m = SubMenuScreen(rec, ["Resume", "Messages", "Stop"])
    assert m._has_nomux is True
    assert m._nomux_index == 3
    assert m._has_ahp is True
    assert m._ahp_index == 4
    assert m.no_mux is False
    assert m.ahp is False
    # No launch verb -> not offered.
    assert SubMenuScreen(rec, ["Messages", "Sync"])._has_nomux is False
    # Bare resume WITHOUT Open/Resume -> not offered (it already makes a mux).
    assert SubMenuScreen(rec, ["Bare resume", "Messages"])._has_nomux is False


def test_remote_submenu_does_not_offer_ahp() -> None:
    from worktree_manager.production_picker.picker_tui.engine import SubMenuScreen

    rec = {
        "raw": {"id": "wtX"},
        "id4": "wtX",
        "title": "t",
        "is_local": False,
    }
    menu = SubMenuScreen(rec, ["Resume", "Messages"])

    assert menu._has_nomux is True
    assert menu._has_ahp is False
    assert menu._ahp_index is None


def test_ahp_owned_worktree_offers_explicit_disposal_action() -> None:
    src = _verb_fixture_source()
    screen = PickerScreen(src, live=False)
    setup_sync: Callable[[], None] = screen.setup_sync_for_tests
    worktrees: _WorktreeListTestAccess = screen
    setup_sync()
    rec = worktrees.list_records()[0]
    rec["execution_leg"] = {
        "provider": "ahp",
        "state": "active",
        "binding_revision": 2,
        "blob": {"session_id": "session-1"},
    }

    actions, _extensions = screen._wt_submenu_verbs(rec)

    assert "Dispose hosted session" in actions


def test_open_submenu_ahp_toggle_is_arrow_reachable() -> None:
    src = _verb_fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()
            recs = worktrees.list_records()
            by_id4 = {w["id4"]: i for i, w in enumerate(recs)}
            scr.sel = ("L", by_id4["stop"])
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            assert menu.ahp is False
            ahp_index = menu._ahp_index
            assert ahp_index is not None
            for _ in range(ahp_index):
                await pilot.press("down")
            await pilot.press("space")
            assert menu.ahp is True
            for _ in range(menu._ahp_index):
                await pilot.press("up")
            await pilot.press("enter")
            await _wait_for_picker_result(app, pilot)
        assert app.result["options"]["ahp"] is True
        assert "no_mux" not in app.result["options"]

    asyncio.run(run())


def test_open_submenu_modifiers_can_be_combined() -> None:
    """Phase 3b's backend/presentation split is real in the picker: the
    local Resume/Open submenu can enable BOTH No Mux and AHP before launching,
    proving the toggles are independent rather than a single exclusive mode."""
    src = _verb_fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()
            recs = worktrees.list_records()
            by_id4 = {w["id4"]: i for i, w in enumerate(recs)}
            scr.sel = ("L", by_id4["stop"])
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            assert menu._actions[0] == "Resume"
            assert menu._nomux_index is not None
            assert menu._ahp_index is not None
            for _ in range(menu._nomux_index):
                await pilot.press("down")
            await pilot.press("space")
            assert menu.no_mux is True
            await pilot.press("down")
            await pilot.press("space")
            assert menu.ahp is True
            for _ in range(menu._ahp_index):
                await pilot.press("up")
            await pilot.press("enter")
            await _wait_for_picker_result(app, pilot)
        assert app.result["action"] == "resume"
        assert app.result["options"]["no_mux"] is True
        assert app.result["options"]["ahp"] is True

    asyncio.run(run())


def test_open_submenu_no_mux_toggle_on_resume() -> None:
    """#4043: a STOPPED worktree (verb = Resume, no live mux) now offers the
    arrow-reachable No Mux row, and toggling it threads ``no_mux`` into the
    resume decision -- previously the toggle rode Open only, so a stopped
    worktree could not be resumed without the mux wrapper."""
    src = _verb_fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()
            recs = worktrees.list_records()
            by_id4 = {w["id4"]: i for i, w in enumerate(recs)}

            scr.sel = ("L", by_id4["stop"])
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            assert menu._actions[0] == "Resume"      # stopped -> Resume verb
            assert menu._nomux_index is not None      # No Mux row now present
            # Arrow down onto the No Mux row and toggle it (arrows alone).
            for _ in range(menu._nomux_index):
                await pilot.press("down")
            await pilot.press("space")
            await pilot.pause()
            assert menu.no_mux is True
            # Arrow back up to Resume and launch.
            for _ in range(menu._nomux_index):
                await pilot.press("up")
            await pilot.press("enter")
            await _wait_for_picker_result(app, pilot)
        assert app.result["action"] == "resume"
        assert app.result["options"]["no_mux"] is True

    asyncio.run(run())


def test_submenu_offers_messages_only_with_a_session() -> None:
    """The read-only 'Messages' peek is offered for any worktree that could have
    a session (live or stopped), but not for a positively-sessionless one."""
    src = _verb_fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()
            by_id4 = {w["id4"]: i for i, w in enumerate(worktrees.list_records())}

            for tag in ("live", "stop"):
                scr.sel = ("L", by_id4[tag])
                worktrees._open_submenu()
                await pilot.pause()
                menu = _sub_menu(scr)
                assert menu is not None
                assert "Messages" in menu._actions, tag
                scr.app.pop_screen()
                await pilot.pause()

            scr.sel = ("L", by_id4["none"])       # sessionless -> no peek
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            assert "Messages" not in menu._actions

    asyncio.run(run())


def test_msgview_local_load_populates_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enter on 'Messages' loads the local worktree through the provider CLI."""
    from worktree_manager import engine_client
    from worktree_manager.production_picker import context

    monkeypatch.setattr(context, "project", lambda: "example")
    monkeypatch.setattr(
        engine_client,
        "list_worktree_sessions",
        lambda *_a, **_k: [{"id": "sess-abc12345", "is_head": True}],
    )
    payload = {"session_id": "sess-abc12345",
               "messages": [{"role": "user", "text": "do the thing"},
                            {"role": "assistant", "text": "done"}],
               "count": 2}
    monkeypatch.setattr(
        engine_client,
        "recent_worktree_messages",
        lambda *_a, **_k: dict(payload),
    )

    src = _verb_fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()
            by_id4 = {w["id4"]: i for i, w in enumerate(worktrees.list_records())}
            scr.sel = ("L", by_id4["stop"])
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            for _ in range(menu._actions.index("Messages")):
                await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()
            assert not _sub_menu_open(scr)
            assert scr.msgview is not None
            assert _msgview_open(scr)          # native viewer modal is up
            # Wait for the daemon loader thread to resolve.
            for _ in range(200):
                if scr.msgview and not scr.msgview["loading"]:
                    break
                await pilot.pause()
                time.sleep(0.01)
            assert scr.msgview["loading"] is False
            assert scr.msgview["error"] is None
            assert [m["text"] for m in scr.msgview["messages"]] == [
                "do the thing", "done"]
            assert scr.msgview["session_id"] == "sess-abc12345"
            await pilot.pause()                # let the viewer repaint the result
            # Esc through the real keyboard pipeline closes it: the screen
            # dismisses and the engine clears the viewer.
            await pilot.press("escape")
            await pilot.pause()
            assert not _msgview_open(scr)
            assert scr.msgview is None

    asyncio.run(run())


def test_sessions_verb_gated_on_registered_session_count() -> None:
    """#3307 Phase 7: the "Sessions" sub-menu verb is offered whenever a
    worktree has at least one registered session (``session_count``),
    independent of current liveness -- unlike "Messages" (gated off
    ``sessionless``), a stopped worktree's session HISTORY is still worth
    browsing. The cold-start ("none", session_count=0) row never offers it."""
    src = _verb_fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()
            recs = worktrees.list_records()
            by_id4 = {w["id4"]: i for i, w in enumerate(recs)}

            for key in ("live", "stop"):
                scr.sel = ("L", by_id4[key])
                worktrees._open_submenu()
                await pilot.pause()
                menu = _sub_menu(scr)
                assert menu is not None
                assert "Sessions" in menu._actions, key
                scr.app.pop_screen()
                await pilot.pause()

            scr.sel = ("L", by_id4["none"])
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            assert "Sessions" not in menu._actions

    asyncio.run(run())


def test_sessionsview_local_load_populates_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enter on 'Sessions' loads the worktree's full session registry through
    the provider CLI and renders id/state/started/ended/turns/head -- the
    #3307 Phase 7 dedicated history browse, distinct from Messages' abbreviated
    per-session list."""
    from rich.text import Text

    from worktree_manager import engine_client
    from worktree_manager.production_picker import context

    monkeypatch.setattr(context, "project", lambda: "example")
    monkeypatch.setattr(
        engine_client,
        "list_worktree_sessions",
        lambda *_a, **_k: [
            {"id": "sess-head-0001", "is_head": True, "state": "active",
             "turn_count": 7, "started_at_marker": "2026-06-27T17:00:00",
             "ended_at_marker": None},
            {"id": "sess-pred-0002", "is_head": False, "state": "handed-off",
             "turn_count": 3, "started_at_marker": "2026-06-27T16:00:00",
             "ended_at_marker": "2026-06-27T17:00:00"},
        ],
    )

    src = _verb_fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()
            by_id4 = {w["id4"]: i for i, w in enumerate(worktrees.list_records())}
            scr.sel = ("L", by_id4["stop"])
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            for _ in range(menu._actions.index("Sessions")):
                await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()
            assert not _sub_menu_open(scr)
            assert scr.sessionsview is not None
            assert _sessionsview_open(scr)
            for _ in range(200):
                if scr.sessionsview and not scr.sessionsview["loading"]:
                    break
                await pilot.pause()
                time.sleep(0.01)
            assert scr.sessionsview["loading"] is False
            assert scr.sessionsview["error"] is None
            ids = [s["id"] for s in scr.sessionsview["sessions"]]
            assert ids == ["sess-head-0001", "sess-pred-0002"]
            await pilot.pause()
            view = _sessionsview_screen(scr)
            assert view is not None
            rendered = view._panel().renderable
            assert isinstance(rendered, Text)
            out = rendered.plain
            assert "sess-head" in out
            assert "sess-pred" in out
            assert "\u25cf" in out          # head marker rendered
            # Esc through the real keyboard pipeline closes it.
            await pilot.press("escape")
            await pilot.pause()
            assert not _sessionsview_open(scr)
            assert scr.sessionsview is None

    asyncio.run(run())


def test_wrap_text_wraps_and_hard_splits() -> None:
    """Word-wrap respects width, keeps whole words, and hard-splits a word
    longer than the width."""
    wrap = PickerScreen._wrap_text
    assert wrap("one two three", 8) == ["one two", "three"]
    # A word longer than the width is hard-split (width floored at 8).
    assert wrap("abcdefghij", 8) == ["abcdefgh", "ij"]
    # Preserved newline; empty input yields a single empty line.
    assert wrap("a\nb", 10) == ["a", "b"]
    assert wrap("", 10) == [""]


def test_submenu_stop_starts_single_item_restart_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enter on 'Stop' launches a one-item op=restart progress run through the
    real maintenance executor path (not a mock note)."""
    monkeypatch.setenv("AGENT_WORKTREES_PICKER_REAL_OPS", "1")
    from worktree_manager.production_picker.picker_tui import maintenance as mnt

    started: _Record = {}

    class _FakeExec:
        def __init__(self, op: str, tasks: list[tuple[str, object]]) -> None:
            started["op"] = op
            started["n"] = len(tasks)

        def start(self) -> None:
            started["started"] = True

        def state(self, key: str) -> str:
            return "done"

        def is_done(self) -> bool:
            return True

        def counts(self) -> tuple[int, int, int]:
            return (started.get("n", 0), 0, 0)

    monkeypatch.setattr(mnt, "MaintenanceExecutor", _FakeExec)
    monkeypatch.setattr(
        mnt, "build_tasks",
        lambda op, recs, src, **kw: [(w["id4"], None) for w in recs])

    src = _verb_fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            poll_executor: Callable[[], None] = scr._poll_executor
            worktrees: _WorktreeListTestAccess = scr
            scr.machine_idx = worktrees.local_index()
            await pilot.pause()
            recs = worktrees.list_records()
            i = next(j for j, w in enumerate(recs) if w["id4"] == "live")
            scr.sel = ("L", i)
            worktrees._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            for _ in range(menu._actions.index("Stop")):
                await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()
            assert scr.progress is not None
            assert scr.progress["op"] == "restart"
            assert scr.progress["verb"] == "Stop"
            assert len(scr.progress["items"]) == 1
            assert started.get("op") == "restart"
            assert started.get("started") is True
            poll_executor()
            assert scr.progress["done"] is True
            await pilot.pause()

    asyncio.run(run())


def test_new_worktree_decision_exits() -> None:
    """New worktree… opens the merged options+prompt dialog; Create exits
    with a decision directly -- no second screen (Phase A, folded the
    optional seed prompt into this one dialog's own content stack:
    header -> prompt -> options -> buttons)."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            activate: Callable[[], None] = scr._activate
            active_button: Callable[[], str | None] = scr.active_button
            scr.htab = 0
            scr.btn_idx = 0
            scr.sel = ("BTN", 0)
            assert active_button() == "N"
            activate()                 # opens the options dialog (#1346)
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            from worktree_manager.production_picker.picker_tui.engine import FocusGroup
            # optmenu opens focused on the Create button group (native focus) --
            # Create stays the default stop even with the prompt field present.
            assert dlg.query_one("#scope-buttons", FocusGroup).has_focus
            assert all(not o["on"] for o in dlg._dlg["opts"])
            await pilot.press("enter")      # confirm Create, no options, blank prompt
            await _wait_for_launch_confirmation(pilot)
        assert app.result is not None
        assert app.result["action"] == "new"
        assert app.result["is_local"] is True
        assert app.result["options"] == {
            "anchor": False,
            "no_mux": False, "ahp": False, "local_model": False,
            "seed_prompt": "",
        }

    asyncio.run(run())


def test_new_worktree_dialog_focus_stops_prompt_list_buttons() -> None:
    """The merged dialog's content stack is header -> prompt -> options ->
    buttons, with exactly three Tab stops (prompt box, options list,
    buttons) -- Create is the default stop, and Tab cycles forward through
    the other two and wraps. Enter from the prompt box jumps straight to
    Create (not the options list) -- the prompt is almost always left blank
    or typed-and-done, so the common "just launch" case shouldn't need an
    extra Tab/Shift+Tab after it."""
    from textual.widgets import SelectionList
    from worktree_manager.production_picker.picker_tui.engine import FocusGroup
    from worktree_manager.production_picker.picker_tui.field_widgets import (
        _AutoExpandTextArea,
    )
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            activate: Callable[[], None] = scr._activate
            scr.htab = 0
            scr.btn_idx = 0
            scr.sel = ("BTN", 0)
            activate()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            buttons = dlg.query_one("#scope-buttons", FocusGroup)
            prompt_box = dlg.query_one("#q-0", _AutoExpandTextArea)
            options = dlg.query_one("#scope-opts", SelectionList)
            assert buttons.has_focus          # default: Create
            await pilot.press("tab")
            assert prompt_box.has_focus       # wraps forward to the prompt box
            await pilot.press("tab")
            assert options.has_focus          # then the options list
            await pilot.press("tab")
            assert buttons.has_focus          # then back to the buttons

            # Enter from the prompt box jumps straight to the button row,
            # with Create highlighted -- not the options list.
            prompt_box.focus()
            await pilot.pause()
            await pilot.press("enter")
            assert buttons.has_focus
            assert buttons._idx == 0

    asyncio.run(run())


@pytest.mark.parametrize("remote", [False, True])
def test_new_worktree_offers_only_supported_options_and_retains_prompt(monkeypatch: pytest.MonkeyPatch, remote: bool) -> None:
    """New never advertises an unsupported no-bootstrap launch mode."""
    from worktree_manager.production_picker.picker_tui import engine_maintenance_actions as ema
    from worktree_manager.production_picker.picker_tui.field_widgets import (
        _AutoExpandTextArea,
    )
    monkeypatch.setattr(ema, "_SEED_PROMPT_ENABLED", True)
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            open_options: Callable[[], None] = scr._open_optmenu
            target = ("remote-host", "WSL") if remote else src.LOCAL
            monkeypatch.setattr(scr, "create_target", lambda: target)
            open_options()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            dlg.query_one("#q-0", _AutoExpandTextArea).text = "fix the flaky test"
            labels = [o["label"] for o in dlg._dlg["opts"]]
            assert labels == ["Anchor repo", "No Mux"] + ([] if remote else ["AHP"])
            await pilot.press("enter")
            await _wait_for_launch_confirmation(pilot)
        assert app.result is not None
        assert app.result["action"] == "new"
        assert (app.result["machine"], app.result["env"]) == target
        assert app.result["is_local"] is not remote
        assert "bare" not in app.result["options"]
        assert app.result["options"]["seed_prompt"] == "fix the flaky test"

    asyncio.run(run())


def test_new_worktree_no_mux_preserves_seed_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Direct launches use the same staged backend-argv handoff as mux."""
    from worktree_manager.production_picker.picker_tui import engine_maintenance_actions as ema
    from worktree_manager.production_picker.picker_tui.field_widgets import (
        _AutoExpandTextArea,
    )
    monkeypatch.setattr(ema, "_SEED_PROMPT_ENABLED", True)
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            activate: Callable[[], None] = scr._activate
            scr.htab = 0
            scr.btn_idx = 0
            scr.sel = ("BTN", 0)
            activate()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            dlg.query_one("#q-0", _AutoExpandTextArea).text = "fix the flaky test"
            labels = [o["label"] for o in dlg._dlg["opts"]]
            no_mux = labels.index("No Mux")
            await pilot.press("tab")            # buttons -> prompt
            await pilot.press("tab")            # prompt -> options
            for _ in range(no_mux):
                await pilot.press("down")
            await pilot.press("space")          # toggle No Mux on
            await pilot.press("tab")            # options -> buttons
            await pilot.press("enter")          # confirm Create
            await _wait_for_launch_confirmation(pilot)
        assert app.result is not None
        assert app.result["action"] == "new"
        assert app.result["options"]["no_mux"] is True
        assert app.result["options"]["seed_prompt"] == "fix the flaky test"

    asyncio.run(run())


def test_new_worktree_seed_prompt_carries_through(monkeypatch: pytest.MonkeyPatch) -> None:
    """A typed prompt reaches the launch decision with default options."""
    from worktree_manager.production_picker.picker_tui import engine_maintenance_actions as ema
    from worktree_manager.production_picker.picker_tui.field_widgets import (
        _AutoExpandTextArea,
    )
    monkeypatch.setattr(ema, "_SEED_PROMPT_ENABLED", True)
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.htab = 0
            scr.btn_idx = 0
            scr.sel = ("BTN", 0)
            cast(Callable[[], None], scr._activate)()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            dlg.query_one("#q-0", _AutoExpandTextArea).text = "fix the flaky test"
            await pilot.press("enter")          # confirm Create, no options
            await _wait_for_launch_confirmation(pilot)
        assert app.result["action"] == "new"
        assert app.result["options"]["seed_prompt"] == "fix the flaky test"

    asyncio.run(run())


def test_new_worktree_no_mux_option() -> None:
    """The New-worktree options dialog exposes a No-Mux toggle; enabling it
    carries no_mux=True into the launch decision -- on-demand no-mux for a
    fresh worktree, not just Open/Resume (#1225)."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.htab = 0
            scr.btn_idx = 0
            scr.sel = ("BTN", 0)
            cast(Callable[[], None], scr._activate)()                     # opens the options dialog
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            from textual.widgets import SelectionList
            labels = [o["label"] for o in dlg._dlg["opts"]]
            assert "No Mux" in labels
            nm = labels.index("No Mux")
            await pilot.press("tab")            # Create button group -> prompt box
            await pilot.press("tab")            # prompt box -> options
            options = dlg.query_one("#scope-opts", SelectionList)
            assert options.has_focus
            for _ in range(nm):
                await pilot.press("down")
            await pilot.press("space")          # toggle No Mux on
            assert dlg._dlg["opts"][nm]["on"] is True
            await pilot.press("tab")            # options -> button group
            await pilot.press("enter")          # confirm Create
            await _wait_for_launch_confirmation(pilot)
        assert app.result["action"] == "new"
        assert app.result["options"]["no_mux"] is True

    asyncio.run(run())


def test_new_worktree_ahp_option_defaults_off_and_toggles() -> None:
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.htab = 0
            scr.btn_idx = 0
            scr.sel = ("BTN", 0)
            cast(Callable[[], None], scr._activate)()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            labels = [o["label"] for o in dlg._dlg["opts"]]
            ahp = labels.index("AHP")
            assert dlg._dlg["opts"][ahp]["on"] is False
            await pilot.press("tab")            # buttons -> prompt
            await pilot.press("tab")            # prompt -> options
            for _ in range(ahp):
                await pilot.press("down")
            await pilot.press("space")
            await pilot.press("tab")
            await pilot.press("enter")
            await _wait_for_launch_confirmation(pilot)
        assert app.result["options"]["ahp"] is True
        assert app.result["options"]["no_mux"] is False

    asyncio.run(run())


def test_new_worktree_modifiers_can_be_combined() -> None:
    """Create-options AHP and No Mux are independent axes, so a new worktree
    can request the hosted backend without the mux presentation."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.htab = 0
            scr.btn_idx = 0
            scr.sel = ("BTN", 0)
            cast(Callable[[], None], scr._activate)()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            labels = [o["label"] for o in dlg._dlg["opts"]]
            no_mux = labels.index("No Mux")
            ahp = labels.index("AHP")
            await pilot.press("tab")            # buttons -> prompt
            await pilot.press("tab")            # prompt -> options
            for _ in range(no_mux):
                await pilot.press("down")
            await pilot.press("space")
            for _ in range(ahp - no_mux):
                await pilot.press("down")
            await pilot.press("space")
            await pilot.press("tab")
            await pilot.press("enter")
            await _wait_for_launch_confirmation(pilot)
        assert app.result["options"]["no_mux"] is True
        assert app.result["options"]["ahp"] is True

    asyncio.run(run())


def test_remote_new_worktree_options_hide_ahp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remote targets offer native prompts but hide same-machine-only AHP."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            monkeypatch.setattr(scr, "create_target", lambda: ("remote-host", "WSL"))
            cast(Callable[[], None], scr._open_optmenu)()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            labels = [o["label"] for o in dlg._dlg["opts"]]
            assert "AHP" not in labels
            assert dlg._show_prompt is True

    asyncio.run(run())


def test_new_worktree_anchor_option_shows_selected_state() -> None:
    """Space toggles Anchor repo and makes its selected state explicit."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.htab = 0
            scr.btn_idx = 0
            scr.sel = ("BTN", 0)
            cast(Callable[[], None], scr._activate)()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            from rich.text import Text
            from textual.widgets import Static
            prompt = dlg.query_one("#scope-prompt", Static)
            assert "Selected: none" in cast(Text, prompt.render()).plain
            await pilot.press("tab")            # buttons -> prompt box
            await pilot.press("tab")            # prompt box -> options
            await pilot.press("space")
            await pilot.pause()
            assert dlg._dlg["opts"][0]["label"] == "Anchor repo"
            assert dlg._dlg["opts"][0]["on"] is True
            assert "Selected: Anchor repo" in cast(Text, prompt.render()).plain
            await pilot.press("tab")
            await pilot.press("enter")
            await _wait_for_launch_confirmation(pilot)
        assert app.result["action"] == "new"
        assert app.result["options"]["anchor"] is True
        assert app.result["options"]["seed_prompt"] == ""

    asyncio.run(run())


@pytest.mark.parametrize("target", ["remote", "cross-environment"])
def test_new_worktree_remote_target_retains_prompt_and_selected_venue(
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    """Both SSH and cross-environment New use negotiated target admission."""
    from worktree_manager.production_picker.picker_tui import engine_maintenance_actions as ema
    monkeypatch.setattr(ema, "_SEED_PROMPT_ENABLED", True)
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            machine = "remote-host" if target == "remote" else src.LOCAL[0]
            environment = "other-environment"
            monkeypatch.setattr(scr, "create_target", lambda: (machine, environment))
            cast(Callable[[], None], scr._open_optmenu)()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            from worktree_manager.production_picker.picker_tui.engine import FocusGroup
            assert dlg.query_one("#scope-buttons", FocusGroup).has_focus
            assert dlg._show_prompt is True
            from worktree_manager.production_picker.picker_tui.seed_prompt_field import SeedPromptField
            dlg.query_one(SeedPromptField).load_text("remote fixture prompt")
            await pilot.press("enter")
            await _wait_for_launch_confirmation(pilot)
        assert app.result is not None
        assert app.result["action"] == "new"
        assert app.result["machine"] == machine
        assert app.result["env"] == environment and app.result["is_local"] is False
        assert app.result["options"]["seed_prompt"] == "remote fixture prompt"
        from worktree_manager.picker_app import LaunchRequest
        from worktree_manager.seed_launch import require_supported_seed
        require_supported_seed(LaunchRequest(
            project="demo", worktree_id=None,
            mode="new", machine=machine, environment=environment,
            seed_prompt=app.result["options"]["seed_prompt"],
        ))

    asyncio.run(run())


def test_scope_dialog_highlight_is_focus_gated() -> None:
    """#121: an unfocused options list must not paint its cursor highlight -- a
    mere highlighted (not-yet-toggled) Anchor-repo row otherwise reads as a
    selection. The amber block-cursor may only appear while the list holds
    focus; on blur it collapses to the neutral surface colour."""
    src = _fixture_source()
    AMBER = (255, 175, 0)

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.htab = 0
            scr.btn_idx = 0
            scr.sel = ("BTN", 0)
            cast(Callable[[], None], scr._activate)()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            from textual.widgets import SelectionList
            sl = dlg.query_one("#scope-opts", SelectionList)

            def highlight_rgb() -> tuple[int, int, int]:
                c = sl.get_component_styles(
                    "option-list--option-highlighted").background
                return (c.r, c.g, c.b)

            # At open the Create button holds focus; the options list is blurred,
            # so its highlighted row must NOT be amber.
            assert sl.has_focus is False
            assert highlight_rgb() != AMBER

            # Tab into the list: focus arrives, the cursor highlight lights up.
            # (The New-worktree dialog's prompt box is the first Tab-wrap stop
            # now that it's folded into this same dialog -- two Tabs reach the
            # options list: buttons -> prompt -> list.)
            await pilot.press("tab")
            await pilot.press("tab")
            await pilot.pause()
            assert sl.has_focus is True
            assert highlight_rgb() == AMBER

    asyncio.run(run())


def test_scope_dialog_uses_native_selectionlist_and_focusgroup() -> None:
    """#88 NF1: the Clean/Sync + New-worktree options dialog navigates via a
    native Textual ``SelectionList`` (checkbox toggles -- one tab-stop, arrow +
    Space; the framework owns focus + checkbox state) and a ``FocusGroup`` button
    row (one tab-stop, arrow + Enter), not the former hand-rolled
    ``section``/``idx``/``bidx`` over a static ``Panel``. Tab moves between the
    two. Palette pinned to ``$surface`` (regression guard for the dark-blue
    modal)."""
    from worktree_manager.production_picker.picker_tui.engine import FocusGroup
    from textual.widgets import SelectionList
    src = _maint_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            scr.sel = ("BTN", 0)
            scr.btn_idx = cast(Callable[[], list[str]], scr.button_set)().index("K")
            cast(Callable[[], None], scr._activate)()                       # open the Clean modal
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            sel = dlg.query_one("#scope-opts", SelectionList)
            btns = dlg.query_one("#scope-buttons", FocusGroup)
            assert sel.option_count == len(dlg._dlg["opts"])
            assert sel.has_focus                  # Clean opens on the toggle list
            # Palette consistency: native list on $surface, not the bluer $panel.
            assert sel.styles.background == app.screen_stack[0].styles.background
            # Tab moves to the FocusGroup button row (each is one tab-stop).
            await pilot.press("tab")
            assert btns.has_focus

    asyncio.run(run())


def _setup_unmounted_picker(screen: PickerScreen) -> None:
    cast(Callable[[], None], screen.setup_sync_for_tests)()


def _drain(is_done: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_done():
            return
        time.sleep(0.02)
    raise AssertionError("executor did not finish")


def test_maintenance_executor_cleanup_states() -> None:
    from worktree_manager.production_picker.picker_tui import maintenance as mnt

    def boom() -> _Record:
        raise RuntimeError("kaboom")

    tasks: list[tuple[mnt.TaskKey, mnt.Task]] = [
        ("a", lambda: {"removed": True, "ok": True}),
        ("b", lambda: {"removed": False, "ok": False, "reason": "unsafe"}),
        ("c", boom),
    ]
    ex = mnt.MaintenanceExecutor("cleanup", tasks)
    ex.start()
    _drain(ex.is_done)
    assert ex.state("a") == "done"
    assert ex.state("b") == "failed"
    assert ex.state("c") == "failed"
    assert ex.counts() == (1, 2, 0)
    result = ex.result("c")
    assert result is not None
    assert result["reason"] == "kaboom"


def test_maintenance_executor_sync_uptodate_is_success() -> None:
    from worktree_manager.production_picker.picker_tui import maintenance as mnt

    tasks: list[tuple[mnt.TaskKey, mnt.Task]] = [
        ("a", lambda: {"updated": True, "reason": "updated", "behind": 2}),
        ("b", lambda: {"updated": False, "reason": "up-to-date"}),
        ("c", lambda: {"updated": False, "reason": "ahead"}),
    ]
    ex = mnt.MaintenanceExecutor("sync", tasks)
    ex.start()
    _drain(ex.is_done)
    assert ex.state("a") == "done"   # fast-forwarded
    assert ex.state("b") == "done"   # already current
    assert ex.state("c") == "failed"  # skipped (ahead)


def test_maintenance_executor_restart_states() -> None:
    """restart maps on the primitive's ``ok``: a graceful/hard/none stop is
    success; a failed hard-kill is a failed item."""
    from worktree_manager.production_picker.picker_tui import maintenance as mnt

    tasks: list[tuple[mnt.TaskKey, mnt.Task]] = [
        ("a", lambda: {"had_session": True, "method": "graceful", "ok": True}),
        ("b", lambda: {"had_session": True, "method": "hard", "ok": True}),
        ("c", lambda: {"had_session": False, "method": "none", "ok": True}),
        ("d", lambda: {"had_session": True, "method": "failed", "ok": False}),
    ]
    ex = mnt.MaintenanceExecutor("restart", tasks)
    ex.start()
    _drain(ex.is_done)
    assert ex.state("a") == "done"   # graceful quit
    assert ex.state("b") == "done"   # hard mux kill
    assert ex.state("c") == "done"   # nothing was running
    assert ex.state("d") == "failed"  # kill failed


def test_make_task_local_restart_calls_provider_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """A local restart task crosses the same JSON process boundary as remote."""
    from worktree_manager import engine_client
    from worktree_manager.production_picker.picker_tui import maintenance as mnt
    seen: dict[str, object] = {}

    def _fake_json(
        project: str | None,
        args: list[str],
        *,
        timeout: float,
        allow_nonzero: bool,
    ) -> _Record:
        seen.update(
            project=project,
            args=args,
            timeout=timeout,
            allow_nonzero=allow_nonzero,
        )
        return {"had_session": True, "method": "graceful", "ok": True}

    monkeypatch.setattr(engine_client, "run_json", _fake_json)
    src = types.SimpleNamespace(LOCAL=("M", "Win"))
    tasks = mnt.build_tasks(
        "restart",
        [{"id4": "wxyz", "raw": {"id": "wt-wxyz"}, "machine": "M", "env": "Win"}],
        src, project="demo")
    (_key, fn) = tasks[0]
    res = fn()
    assert seen == {
        "project": "demo",
        "args": ["restart", "wt-wxyz", "--json"],
        "timeout": 120,
        "allow_nonzero": True,
    }
    assert res["ok"] is True


def test_build_tasks_rejects_explicit_empty_project() -> None:
    from worktree_manager.production_picker.picker_tui import maintenance as mnt

    src = types.SimpleNamespace(LOCAL=("M", "Win"))
    with pytest.raises(ValueError, match="project must not be empty"):
        mnt.build_tasks("restart", [], src, project="")


def test_cleanup_extra_confirm_gate_and_real_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Beyond-clean cleanup requires an extra confirm, then runs the executor."""
    monkeypatch.setenv("AGENT_WORKTREES_PICKER_REAL_OPS", "1")
    from worktree_manager.production_picker.picker_tui import maintenance as mnt

    started = {}

    class _FakeExec:
        def __init__(
            self,
            op: str,
            tasks: list[tuple[str | None, Callable[[], _Record] | None]],
        ) -> None:
            started["n"] = len(tasks)

        def start(self) -> None:
            started["started"] = True

        def state(self, key: str | None) -> str:
            return "done"

        def is_done(self) -> bool:
            return True

        def counts(self) -> tuple[int, int, int]:
            return (started.get("n", 0), 0, 0)

    monkeypatch.setattr(mnt, "MaintenanceExecutor", _FakeExec)
    monkeypatch.setattr(
        mnt, "build_tasks",
        lambda op, recs, src, **kw: [(w["id4"], None) for w in recs])

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            assert scr.real_ops is True
            scr.machine_idx = _local_picker_index(scr)
            cast(Callable[[], None], scr._open_cleanup)()
            await pilot.pause()
            dlg = _scope_dlg(scr)
            assert dlg is not None
            # Select a beyond-clean scope (Unused) -> extra confirm required.
            for o in dlg._dlg["opts"]:
                o["on"] = o["label"] in ("Merged & finalized", "Unused")
            await pilot.press("tab")             # section 0 -> Confirm button
            await pilot.press("enter")           # confirm -> _confirm_cleanup
            await pilot.pause()
            assert not _scope_dlg_open(scr)
            assert scr.progress is not None
            assert scr.progress["armed"] is False   # gated
            assert scr.executor is None              # not started yet
            # The gate is a native ProgressScreen now (#88 F4): Enter through the
            # real keyboard pipeline arms it and starts the executor, and the
            # dialog stays up (working), not dismissed.
            assert _progress_open(scr)
            await pilot.press("enter")               # confirm gate -> arm
            await pilot.pause()
            assert scr.progress["armed"] is True
            assert started.get("started") is True
            assert _progress_open(scr)               # still up, now working
            scr._poll_executor()
            assert scr.progress["done"] is True
            # Enter on the done run closes it: the screen dismisses and the
            # engine clears the run.
            await pilot.press("enter")
            await pilot.pause()
            assert not _progress_open(scr)
            assert scr.progress is None

    asyncio.run(run())


# ---- prefetch cancellation (picker-perf bug: orphaned SSH list workers) ----

def _sleeper_argv(seconds: int) -> list[str]:
    import sys
    return [sys.executable, "-c", f"import time; time.sleep({seconds})"]


def test_live_loader_spawn_tracks_and_unregisters() -> None:
    """``_spawn`` runs a child, returns a CompletedProcess, and leaves no
    tracked process behind once it completes."""
    import subprocess
    import sys

    from worktree_manager.production_picker.picker_tui import data_ssh

    make_loader = cast(Callable[[list[data_ssh.Source]], data_ssh.LiveLoader], data_ssh.LiveLoader)

    loader = make_loader([])
    spawn = cast(Callable[[list[str], float], subprocess.CompletedProcess[str]], loader._spawn)
    proc = spawn([sys.executable, "-c", "print('hi')"], 15)
    assert proc.returncode == 0
    assert "hi" in proc.stdout
    with loader._procs_lock:
        assert loader._procs == []   # unregistered after completion


def test_live_loader_spawn_after_cancel_raises() -> None:
    """Once cancelled, the loader refuses to spawn new prefetch children."""
    import subprocess
    import sys

    import pytest

    from worktree_manager.production_picker.picker_tui import data_ssh

    make_loader = cast(Callable[[list[data_ssh.Source]], data_ssh.LiveLoader], data_ssh.LiveLoader)

    loader = make_loader([])
    cast(Callable[[], None], loader.cancel)()
    with pytest.raises(RuntimeError):
        spawn = cast(Callable[[list[str], float], subprocess.CompletedProcess[str]], loader._spawn)
        spawn([sys.executable, "-c", "pass"], 5)


def test_live_loader_cancel_kills_inflight_prefetch() -> None:
    """The core fix: cancelling the loader kills an in-flight prefetch child so
    it can't orphan into a heavy git-classify after the picker exits."""
    import subprocess
    import threading
    import time

    from worktree_manager.production_picker.picker_tui import data_ssh

    make_loader = cast(Callable[[list[data_ssh.Source]], data_ssh.LiveLoader], data_ssh.LiveLoader)

    loader = make_loader([])
    result: dict[str, subprocess.CompletedProcess[str] | Exception] = {}
    spawn = cast(Callable[[list[str], float], subprocess.CompletedProcess[str]], loader._spawn)

    def run() -> None:
        try:
            result["proc"] = spawn(_sleeper_argv(30), 30)
        except Exception as exc:  # pragma: no cover - failure path
            result["err"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()

    # Wait until the child is registered as in-flight.
    for _ in range(100):
        with loader._procs_lock:
            if loader._procs:
                break
        time.sleep(0.05)
    with loader._procs_lock:
        assert loader._procs, "prefetch child should be tracked while running"
        child = loader._procs[0]

    cast(Callable[[], None], loader.cancel)()
    t.join(timeout=15)

    assert not t.is_alive(), "spawn thread must unblock after cancel kills child"
    assert child.poll() is not None, "the prefetch child must be dead"
    with loader._procs_lock:
        assert loader._procs == [], "tracked child must be removed after cancel"


def test_screen_on_unmount_cancels_loader() -> None:
    """Teardown cancels both fleet and standalone provider process owners."""
    from worktree_manager.production_picker.picker_tui import data_local
    from worktree_manager.production_picker.picker_tui.engine import PickerScreen

    screen = PickerScreen(data_local, live=True)
    cancelled = {"fleet": False, "provider": False}

    class _FakeLoader:
        def __init__(self, key: str) -> None:
            self.key = key

        def cancel(self) -> None:
            cancelled[self.key] = True

    screen.loader = _FakeLoader("fleet")
    screen._provider_loader = _FakeLoader("provider")
    cast(Callable[[], None], screen.on_unmount)()
    assert cancelled == {"fleet": True, "provider": True}


def test_provider_runner_cannot_be_created_after_unmount() -> None:
    from worktree_manager.production_picker.picker_tui import data_local
    from worktree_manager.production_picker.picker_tui.engine import PickerScreen

    screen = PickerScreen(data_local, live=False)
    cast(Callable[[], None], screen.on_unmount)()

    with pytest.raises(RuntimeError, match="cancelled"):
        cast(Callable[[], object], screen._provider_runner)()


def test_live_provider_runner_cannot_be_reused_after_unmount() -> None:
    from worktree_manager.production_picker.picker_tui import data_local
    from worktree_manager.production_picker.picker_tui.engine import PickerScreen

    screen = PickerScreen(data_local, live=True)

    class _FakeLoader:
        def cancel(self) -> None:
            pass

        def _spawn(self, argv: list[str], timeout: float) -> None:  # pragma: no cover - must not run
            raise AssertionError("cancelled loader must not be reused")

    screen.loader = _FakeLoader()
    cast(Callable[[], None], screen.on_unmount)()

    with pytest.raises(RuntimeError, match="cancelled"):
        cast(Callable[[], object], screen._provider_runner)()


def test_update_indicator_focus_glyph_and_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """The launcher-stage update state drives the version glyph, the focusable
    refresh stop, and the refresh decision (#1430)."""
    from worktree_manager.production_picker.picker_tui.engine import PickerScreen

    src = _fixture_source()
    s = PickerScreen(src, live=False)
    _setup_unmounted_picker(s)
    s.htab = 0
    s.frame = 0

    # current: informational only -> no focus stop, checkmark glyph.
    s.update_state = "current"
    assert ("UPD", 0) not in cast(Callable[[], list[tuple[str, int]]], s.stops)()
    assert not s._update_actionable()
    segment = s._update_seg(False)
    assert segment is not None
    assert "\u2713" in segment.plain          # ✓

    # paused: truthful informational state with no refresh action.
    s.update_state = "paused"
    assert ("UPD", 0) not in cast(Callable[[], list[tuple[str, int]]], s.stops)()
    assert not s._update_actionable()
    segment = s._update_seg(False)
    assert segment is not None
    assert "\u2016" in segment.plain          # ‖
    assert "Updates paused" in "".join(row.plain for row in s.topbar(118))

    # available: focusable refresh stop, refresh glyph.
    s.update_state = "available"
    assert ("UPD", 0) in cast(Callable[[], list[tuple[str, int]]], s.stops)()
    assert s._update_actionable()
    segment = s._update_seg(False)
    assert segment is not None
    assert "\u21bb" in segment.plain          # ↻

    # checking: a spinner segment, still not a focus target.
    s.update_state = "checking"
    assert ("UPD", 0) not in cast(Callable[[], list[tuple[str, int]]], s.stops)()
    assert s._update_seg(False) is not None

    # idle: no segment at all.
    s.update_state = "idle"
    assert s._update_seg(False) is None

    # Enter on the refresh icon records an action=refresh decision.
    captured: _Record = {}
    monkeypatch.setattr(s, "_decide", captured.update)
    s.update_state = "available"
    s.sel = ("UPD", 0)
    cast(Callable[[], None], s._activate)()
    assert captured == {"action": "refresh"}


def test_orphan_chip_appears_in_status_text_when_orphans_present() -> None:
    """Orphan details remain available without a technical counter in chrome."""
    from rich.text import Text

    s = PickerScreen(_fixture_source(), live=False)
    _setup_unmounted_picker(s)
    s.htab = 0
    assert s._orphans == []
    assert "orphaned" not in s.status_text(False).plain

    s._orphans = [{"kind": "codespace", "ref": "cs-1"}]
    text = s.status_text(False).plain
    assert "obligation" not in text and "details" not in text
    assert "\u26a0" in text   # ⚠
    compact = s.status_text(True).plain
    assert compact.endswith("\u26a0")
    assert "obligation" not in compact
    assert "o: Doctor" in cast(Callable[[int], Text], s.footer)(48).plain


class _PollOrphanState(Protocol):
    def __call__(self, *, force: bool = False) -> None: ...


def test_poll_orphan_state_fetches_from_source_orphans(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_poll_orphan_state`` reads the data source's optional ``orphans()``
    hook off the render thread (via ``_run_bg``) and caches the result."""
    s = PickerScreen(_fixture_source(), live=False)
    _setup_unmounted_picker(s)

    def _sync_run_bg(
        _label: str,
        work: Callable[[], list[_Record]],
        done: Callable[[list[_Record]], None] | None = None,
        **_kwargs: object,
    ) -> None:
        result = work()
        if done is not None:
            done(result)

    monkeypatch.setattr(s, "_run_bg", _sync_run_bg)
    s.src.orphans = lambda: [{"kind": "codespace", "ref": "cs-9"}]

    cast(_PollOrphanState, s._poll_orphan_state)(force=True)
    assert s._orphans == [{"kind": "codespace", "ref": "cs-9"}]


def test_poll_orphan_state_is_a_noop_when_source_lacks_orphans_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fixture/provider source with no ``orphans()`` attribute at all (the
    common case -- most tests' ``_fixture_source()`` has none) must never
    raise; the chip simply never appears."""
    s = PickerScreen(_fixture_source(), live=False)
    _setup_unmounted_picker(s)
    assert not hasattr(s.src, "orphans")

    def _sync_run_bg(
        _label: str,
        work: Callable[[], list[_Record]],
        done: Callable[[list[_Record]], None] | None = None,
        **_kwargs: object,
    ) -> None:
        result = work()
        if done is not None:
            done(result)

    monkeypatch.setattr(s, "_run_bg", _sync_run_bg)
    cast(_PollOrphanState, s._poll_orphan_state)(force=True)
    assert s._orphans == []


def test_poll_orphan_state_discards_an_older_in_flight_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each ``_poll_orphan_state`` call starts its own independent
    background thread, so an older (slower) request can finish AFTER a
    newer one. The older request's result must never clobber the newer
    snapshot -- the generation guard in ``_done`` must reject it."""
    s = PickerScreen(_fixture_source(), live=False)
    _setup_unmounted_picker(s)

    pending_done: list[tuple[list[_Record], Callable[[list[_Record]], None]]] = []

    def _deferred_run_bg(
        _label: str,
        work: Callable[[], list[_Record]],
        done: Callable[[list[_Record]], None] | None = None,
        **_kwargs: object,
    ) -> None:
        # Run `work()` immediately (as the real thread would, eventually),
        # but stash `done` so the TEST controls completion order instead of
        # the real (indeterminate) thread-scheduling order.
        result = work()
        assert done is not None
        pending_done.append((result, done))

    monkeypatch.setattr(s, "_run_bg", _deferred_run_bg)

    poll = cast(_PollOrphanState, s._poll_orphan_state)
    s.src.orphans = lambda: [{"kind": "codespace", "ref": "cs-OLD"}]
    poll(force=True)                               # generation 1, queued
    s.src.orphans = lambda: [{"kind": "codespace", "ref": "cs-NEW"}]
    poll(force=True)                               # generation 2, queued

    assert len(pending_done) == 2
    # The NEWER request (generation 2) completes first...
    pending_done[1][1](pending_done[1][0])
    assert s._orphans == [{"kind": "codespace", "ref": "cs-NEW"}]
    # ...then the OLDER, slower request (generation 1) finally completes --
    # its stale result must be discarded, not re-applied over the newer one.
    pending_done[0][1](pending_done[0][0])
    assert s._orphans == [{"kind": "codespace", "ref": "cs-NEW"}]


def test_poll_orphan_state_respects_the_cache_ttl_unless_forced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = PickerScreen(_fixture_source(), live=False)
    _setup_unmounted_picker(s)
    calls: list[int] = []

    def orphans() -> list[_Record]:
        calls.append(1)
        return []

    s.src.orphans = orphans

    def _sync_run_bg(
        _label: str,
        work: Callable[[], list[_Record]],
        done: Callable[[list[_Record]], None] | None = None,
        **_kwargs: object,
    ) -> None:
        result = work()
        if done is not None:
            done(result)

    monkeypatch.setattr(s, "_run_bg", _sync_run_bg)
    poll = cast(_PollOrphanState, s._poll_orphan_state)
    poll()
    poll()   # within the TTL -- no second fetch
    assert len(calls) == 1
    poll(force=True)
    assert len(calls) == 2


def test_poll_orphan_state_always_fetches_on_a_fresh_low_uptime_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: a just-booted host/container's ``time.monotonic()`` can
    read well under ``_ORPHAN_POLL_SECS`` (120s). The cache must key off
    "never polled yet" (``None``), not a bare ``0.0`` timestamp -- comparing
    a real small monotonic reading against literal ``0.0`` wrongly looks
    "already fresh" and skips the very first fetch."""
    s = PickerScreen(_fixture_source(), live=False)
    _setup_unmounted_picker(s)
    calls: list[int] = []

    def orphans() -> list[_Record]:
        calls.append(1)
        return []

    s.src.orphans = orphans

    def _sync_run_bg(
        _label: str,
        work: Callable[[], list[_Record]],
        done: Callable[[list[_Record]], None] | None = None,
        **_kwargs: object,
    ) -> None:
        result = work()
        if done is not None:
            done(result)

    monkeypatch.setattr(s, "_run_bg", _sync_run_bg)
    monkeypatch.setattr(time, "monotonic", lambda: 5.0)

    cast(_PollOrphanState, s._poll_orphan_state)()
    assert len(calls) == 1


def test_o_key_opens_orphanage_screen_listing_the_cached_entries() -> None:
    from worktree_manager.production_picker.picker_tui.orphanage import OrphanageScreen

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()
            scr._orphans = [
                {"kind": "codespace", "ref": "cs-1", "source_worktree": "wt-old"},
            ]
            scr.sel = ("L", 0)
            scr._dispatch_key("o")
            await pilot.pause()
            screens = [s for s in scr.app.screen_stack if isinstance(s, OrphanageScreen)]
            assert screens
            body = screens[0]._body().plain
            assert "cs-1" in body
            assert "wt-old" in body

    asyncio.run(run())


def test_o_key_is_a_noop_when_nothing_is_orphaned() -> None:
    """Never opens an empty/pointless modal -- matches the chip's own
    conditional appearance (``if self._orphans``)."""
    from worktree_manager.production_picker.picker_tui.orphanage import OrphanageScreen

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()
            assert scr._orphans == []
            scr.sel = ("L", 0)
            scr._dispatch_key("o")
            await pilot.pause()
            assert not any(
                isinstance(s, OrphanageScreen) for s in scr.app.screen_stack)

    asyncio.run(run())


def test_manager_update_seg_is_distinct_from_the_engine_update_seg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Manager's own update-availability state (manager_update_state)
    renders via a SEPARATE segment from the engine/marketplace one
    (update_state) -- conflating the two previously made the topbar's
    checkmark next to the version string mean "the engine plugin's staged
    payload is current", not "the Manager itself is current", which read as
    a false assurance when the Manager was actually stale."""
    from worktree_manager.production_picker.picker_tui.engine import PickerScreen

    s = PickerScreen(_fixture_source(), live=False)
    _setup_unmounted_picker(s)
    s.htab = 0

    # idle: no segment (matches the engine segment's own idle behavior).
    s.manager_update_state = "idle"
    assert s._manager_update_seg(False) is None

    # current: a plain checkmark, no focus stop (purely informational).
    s.manager_update_state = "current"
    seg = s._manager_update_seg(False)
    assert seg is not None
    assert "\u2713" in seg.plain                            # ✓
    assert ("MUP", 0) not in cast(Callable[[], list[tuple[str, int]]], s.stops)()

    # available: a short, focusable "↻ Update available" button -- kept
    # terse (no embedded version number or literal command) to match the
    # engine segment's own style and never overflow the topbar.
    s.manager_update_state = "available"
    seg = s._manager_update_seg(False)
    assert seg is not None
    assert "\u21bb" in seg.plain                            # ↻
    assert "Update available" in seg.plain
    assert "worktree-manager update" not in seg.plain
    assert ("MUP", 0) in cast(Callable[[], list[tuple[str, int]]], s.stops)()

    # Enter on the Manager's own update icon records a distinct
    # `action: manager-update` decision (never conflated with `refresh`).
    captured: _Record = {}
    monkeypatch.setattr(s, "_decide", captured.update)
    s.sel = ("MUP", 0)
    cast(Callable[[], None], s._activate)()
    assert captured == {"action": "manager-update"}


def test_manager_update_seg_appears_in_the_topbar_next_to_the_version() -> None:
    from worktree_manager.production_picker.picker_tui.engine import PickerScreen

    s = PickerScreen(_fixture_source(), live=False)
    _setup_unmounted_picker(s)
    s.htab = 0
    s.manager_update_state = "current"
    s.update_state = "idle"
    text = "".join(row.plain for row in s.topbar(140))
    assert "\u2713" in text


def test_manager_and_engine_update_segs_are_distinguishable_when_both_current() -> None:
    """The Manager's own update segment and the engine/marketplace update
    segment are two independent "current" verdicts for two genuinely
    different things (the Manager binary itself vs. the engine/marketplace
    payload). The Manager's own segment must always carry its distinguishing
    `mgr` qualifier, so the two never render as indistinguishable repeated
    bare checkmarks."""
    from worktree_manager.production_picker.picker_tui.engine import PickerScreen

    s = PickerScreen(_fixture_source(), live=False)
    _setup_unmounted_picker(s)
    s.htab = 0
    s.manager_update_state = "current"
    s.update_state = "current"
    text = "".join(row.plain for row in s.topbar(140))
    # The engine segment's own bare checkmark is still present...
    assert "\u2713" in text
    # ...but the Manager's own segment is never a bare, unqualified checkmark
    # -- it always carries its "mgr" qualifier, so the two never render as
    # two identical, unlabeled glyphs.
    assert "mgr\u2713" in text
    # Exactly one bare (unqualified) checkmark remains: the engine's own.
    assert text.count("\u2713") == 2  # "mgr✓" contributes one, the engine's own the other
    assert text.replace("mgr\u2713", "").count("\u2713") == 1


def test_manager_update_seg_stays_short_when_available() -> None:
    """Regression: the Manager's own "available" text used to name the
    remote version and the literal `worktree-manager update` command inline,
    which regularly overflowed the topbar and forced the version/engine
    segments to drop out entirely. It must now stay short."""
    from worktree_manager.production_picker.picker_tui.engine import PickerScreen

    s = PickerScreen(_fixture_source(), live=False)
    _setup_unmounted_picker(s)
    s.htab = 0
    s.manager_update_state = "available"
    s.update_state = "idle"
    text = "".join(row.plain for row in s.topbar(140))
    assert "Update available" in text
    assert "worktree-manager update" not in text
    # The version string still fits alongside the short button at a normal width.
    assert "v" in text


def test_update_icon_is_its_own_region_not_the_pivots() -> None:
    """#g5 split-regions bug: the update refresh icon and the View pivots shared
    zone 'V' and double-highlighted. Focusing the update icon ("UPD", 0) must
    leave the pivot row rendered exactly as when it is unfocused, and only the
    pivot stop ("V", 0) may light the pivots."""
    from worktree_manager.production_picker.picker_tui.engine import PickerScreen

    s = PickerScreen(_fixture_source(), live=False)
    _setup_unmounted_picker(s)
    s.htab = 0
    s.update_state = "available"      # the update icon is a real focus stop

    def htab_styles(sel: tuple[str, int]) -> list[tuple[int, int, str]]:
        s.sel = sel
        l2 = s.topbar(118)[1]         # the pivot (htabs) row
        return [(sp.start, sp.end, str(sp.style)) for sp in l2.spans]

    unfocused = htab_styles(("M", 0))     # nothing in the top row focused
    update_focused = htab_styles(("UPD", 0))
    pivots_focused = htab_styles(("V", 0))

    # Focusing the update icon does NOT touch the pivot row (the bug).
    assert update_focused == unfocused
    # Only focusing the pivot stop highlights the pivots.
    assert pivots_focused != unfocused


def test_mock_mode_default_off_explicit_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mock mode is off by default and never turns on implicitly. It is enabled
    only explicitly: the ``mock_mode`` arg, the canonical env
    ``AGENT_WORKTREES_PICKER_MOCK``, or the deprecated ``..._REAL_OPS=0``.
    ``real_ops`` is exactly ``not mock_mode``."""
    src = _fixture_source()

    def _flags(
        *,
        arg: bool | None = None,
        mock_env: str | None = None,
        realops_env: str | None = None,
    ) -> tuple[bool, bool]:
        monkeypatch.delenv("AGENT_WORKTREES_PICKER_MOCK", raising=False)
        monkeypatch.delenv("AGENT_WORKTREES_PICKER_REAL_OPS", raising=False)
        if mock_env is not None:
            monkeypatch.setenv("AGENT_WORKTREES_PICKER_MOCK", mock_env)
        if realops_env is not None:
            monkeypatch.setenv("AGENT_WORKTREES_PICKER_REAL_OPS", realops_env)

        async def _run() -> tuple[bool, bool]:
            app = PickerApp(src, live=False, mock_mode=arg)
            async with app.run_test(size=(118, 36)):
                scr = app.query_one(PickerScreen)
                return scr.mock_mode, scr.real_ops

        return asyncio.run(_run())

    # Default: real (mock off).
    assert _flags() == (False, True)
    # Explicit arg wins over everything.
    assert _flags(arg=True) == (True, False)
    assert _flags(arg=False, mock_env="1") == (False, True)
    # Canonical env.
    assert _flags(mock_env="1") == (True, False)
    assert _flags(mock_env="0") == (False, True)      # falsey -> off
    assert _flags(mock_env="false") == (False, True)
    # Deprecated alias: REAL_OPS=0 forces mock; =1/unset stays real.
    assert _flags(realops_env="0") == (True, False)
    assert _flags(realops_env="1") == (False, True)


def test_profiles_apply_real_mode_missing_hook_is_honest(monkeypatch: pytest.MonkeyPatch) -> None:
    """In real mode a source with no apply hook does NOT fake success -- it
    reports the gap. (The no-op 'Applied (mock)' only happens in mock mode.)"""
    monkeypatch.delenv("AGENT_WORKTREES_PICKER_MOCK", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_PICKER_REAL_OPS", raising=False)
    src = _profiles_source()
    # Strip the apply hook to simulate a misconfigured real source.
    if hasattr(src, "apply_profile_column"):
        del src.apply_profile_column

    async def run() -> None:
        app = PickerApp(src, live=False)   # real mode
        async with app.run_test(size=(118, 40)):
            scr = app.query_one(PickerScreen)
            assert scr.mock_mode is False
            scr._prof_apply = None
            scr.grid = {(0, 0): True}
            scr.applied = {}
            cast(Callable[[], None], scr._apply_profiles)()
            assert "unavailable" in scr.debug.lower()
            assert "(mock)" not in scr.debug
            assert scr.applied == {}       # nothing was banked

    asyncio.run(run())


def test_profiles_apply_mock_mode_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """In mock mode profiles Apply is a labelled no-op (no writes)."""
    monkeypatch.delenv("AGENT_WORKTREES_PICKER_MOCK", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_PICKER_REAL_OPS", raising=False)
    src = _profiles_source()

    async def run() -> None:
        app = PickerApp(src, live=False, mock_mode=True)
        async with app.run_test(size=(118, 40)):
            scr = app.query_one(PickerScreen)
            assert scr.mock_mode is True
            scr.grid = {(0, 0): True}
            scr.applied = {}
            cast(Callable[[], None], scr._apply_profiles)()
            assert "(mock)" in scr.debug
            assert scr.applied == scr.grid           # banked, but no IO
            assert src._applied_calls == []          # apply hook never called

    asyncio.run(run())



def _wait_state(
    state: Callable[[str,
    str],
    str],
    machine: str,
    env: str,
    want: str,
    timeout: float = 5.0,
) -> str:
    deadline = time.perf_counter() + timeout
    while state(machine, env) != want:
        if time.perf_counter() > deadline:
            break
        time.sleep(0.01)
    return state(machine, env)


def test_live_loader_local_streams_without_blocking_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """start() never blocks on the local source: it threads local too, so the
    picker paints and accepts input immediately while the (sometimes
    multi-second) local git-classification streams in just like the remotes.

    Regression guard for the freeze where a slow local load held the event-loop
    thread inside on_mount -> no paint, no arrow keys -- until every source
    (including the SSH fan-out) had resolved."""
    from worktree_manager.production_picker.picker_tui import data_local, data_ssh

    monkeypatch.setenv("AGENT_WORKTREES_PICKER_STREAM", "0")
    monkeypatch.setattr(data_ssh, "_ssh_log", lambda *args, **kwargs: None)
    sentinel = [{"id4": "abcd", "machine": "anomalous-potato", "env": "Win"}]
    gate = threading.Event()

    def _slow_local(
        m: str | None = None,
        e: str | None = None,
        *,
        classify: bool = True,
        **source: object,
    ) -> list[_Record]:
        gate.wait(5)
        return sentinel

    monkeypatch.setattr(data_local, "load", _slow_local)

    make_source = cast(Callable[..., data_ssh.Source], data_ssh.Source)
    local = make_source("anomalous-potato", "Win", None, local=True)
    remote = make_source("emancipation-cube", "Win", _sleeper_argv(30),
                             local=False, alias="emancipation-cube", shell="pwsh")
    make_loader = cast(Callable[[list[data_ssh.Source]], data_ssh.LiveLoader], data_ssh.LiveLoader)
    loader = make_loader([local, remote])
    t0 = time.perf_counter()
    cast(Callable[[], None], loader.start)()
    elapsed = time.perf_counter() - t0
    try:
        # start() returned immediately -- it did NOT wait on the slow local load.
        assert elapsed < 1.0
        assert cast(Callable[[str, str], str], loader.state)("anomalous-potato", "Win") == "loading"
        # Release the local load; it resolves on its thread and streams in.
        gate.set()
        assert _wait_state(cast(Callable[[str, str], str], loader.state), "anomalous-potato", "Win", "ready") == "ready"
        assert cast(Callable[[], list[_Record]], loader.records)() == sentinel
        # The remote is still loading throughout -- never blocked on.
        assert cast(Callable[[str, str], str], loader.state)("emancipation-cube", "Win") == "loading"
    finally:
        gate.set()
        cast(Callable[[], None], loader.cancel)()


def test_live_loader_reload_local_refetches(monkeypatch: pytest.MonkeyPatch) -> None:
    """reload() re-fetches the local source on a thread so a post-maintenance
    refresh streams back in without blocking the UI (#1421 live re-render)."""
    from worktree_manager.production_picker.picker_tui import data_local, data_ssh

    # The local loader is two-phase (fast classify=False, then full
    # classify=True), so a single load event calls data_local.load more than
    # once. Return the currently-staged rows regardless of call count / phase,
    # and let the test swap what "current" means between start and reload.
    monkeypatch.setenv("AGENT_WORKTREES_PICKER_STREAM", "0")
    state = {"rows": [{"id4": "a"}]}

    def _load(
        m: str | None = None,
        e: str | None = None,
        *,
        classify: bool = True,
        **source: object,
    ) -> list[_Record]:
        return list(state["rows"])

    monkeypatch.setattr(data_local, "load", _load)
    make_source = cast(Callable[..., data_ssh.Source], data_ssh.Source)
    local = make_source("anomalous-potato", "Win", None, local=True)
    make_loader = cast(Callable[[list[data_ssh.Source]], data_ssh.LiveLoader], data_ssh.LiveLoader)
    loader = make_loader([local])
    cast(Callable[[], None], loader.start)()
    assert _wait_state(cast(Callable[[str, str], str], loader.state), "anomalous-potato", "Win", "ready") == "ready"
    assert cast(Callable[[], list[_Record]], loader.records)() == [{"id4": "a"}]
    state["rows"] = [{"id4": "b"}]
    assert cast(Callable[[str, str], bool], loader.reload)("anomalous-potato", "Win") is True
    assert _wait_state(cast(Callable[[str, str], str], loader.state), "anomalous-potato", "Win", "ready") == "ready"
    # Give the reload's two-phase fill a beat to swap the authoritative rows in.
    for _ in range(200):
        if cast(Callable[[], list[_Record]], loader.records)() == [{"id4": "b"}]:
            break
        time.sleep(0.01)
    assert cast(Callable[[], list[_Record]], loader.records)() == [{"id4": "b"}]
    assert cast(Callable[[str, str], bool], loader.reload)("nope", "X") is False


def test_live_loader_local_two_phase_fast_then_fill(monkeypatch: pytest.MonkeyPatch) -> None:
    """Local tab shows fast provisional rows first (classify=False), then swaps
    in the authoritative git-classified rows (classify=True) -- the perf fix so
    a slow/stalled git classification never blocks the whole tab."""
    from worktree_manager.production_picker.picker_tui import data_local, data_ssh

    monkeypatch.setenv("AGENT_WORKTREES_PICKER_STREAM", "0")
    fast_gate = threading.Event()
    full_gate = threading.Event()
    calls = []

    def _load(
        m: str | None = None,
        e: str | None = None,
        *,
        classify: bool = True,
        **source: object,
    ) -> list[_Record]:
        calls.append(classify)
        if classify:
            full_gate.wait(5)
            return [{"id4": "full", "state": "WIP"}]
        fast_gate.wait(5)
        return [{"id4": "fast", "state": "?"}]

    monkeypatch.setattr(data_local, "load", _load)
    make_source = cast(Callable[..., data_ssh.Source], data_ssh.Source)
    local = make_source("anomalous-potato", "Win", None, local=True)
    make_loader = cast(Callable[[list[data_ssh.Source]], data_ssh.LiveLoader], data_ssh.LiveLoader)
    loader = make_loader([local])
    cast(Callable[[], None], loader.start)()
    try:
        # Phase 1 (fast) resolves first -> provisional rows visible, ready.
        fast_gate.set()
        assert _wait_state(cast(Callable[[str, str], str], loader.state), "anomalous-potato", "Win", "ready") == "ready"
        assert cast(Callable[[], list[_Record]], loader.records)() == [{"id4": "fast", "state": "?"}]
        # Phase 2 (full git classification) then swaps authoritative rows in.
        full_gate.set()
        for _ in range(200):
            if cast(Callable[[], list[_Record]], loader.records)() == [{"id4": "full", "state": "WIP"}]:
                break
            time.sleep(0.01)
        assert cast(Callable[[], list[_Record]], loader.records)() == [{"id4": "full", "state": "WIP"}]
        # Fast pass ran without classification; full pass ran with it.
        assert calls[0] is False and True in calls
    finally:
        fast_gate.set()
        full_gate.set()
        cast(Callable[[], None], loader.cancel)()


def test_escape_on_main_view_confirms_before_quit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Esc/q on a main pivot view opens the quit-confirm ModalScreen instead of
    instant-quit; Esc/n stays, y quits, Enter acts on the focused button
    (default Stay) (#1429, migrated to a ModalScreen in #88 F4). Driven through
    the real framework pipeline so keys route to the modal, not the picker."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            quit_called = {"v": False}
            monkeypatch.setattr(app, "exit",
                                lambda *a, **k: quit_called.__setitem__("v", True))

            assert not _quit_modal_open(scr)
            await pilot.press("escape")         # main view -> confirm, no exit
            await pilot.pause()
            assert _quit_modal_open(scr)
            assert quit_called["v"] is False

            await pilot.press("escape")         # Esc in the confirm -> stay
            await pilot.pause()
            assert not _quit_modal_open(scr)
            assert quit_called["v"] is False

            await pilot.press("q")              # q also opens the confirm
            await pilot.pause()
            assert _quit_modal_open(scr)
            await pilot.press("enter")          # default focus = Stay -> cancel
            await pilot.pause()
            assert not _quit_modal_open(scr)
            assert quit_called["v"] is False

            await pilot.press("escape")         # open again
            await pilot.pause()
            await pilot.press("y")              # y -> quit
            await pilot.pause()
            assert quit_called["v"] is True

    asyncio.run(run())


def test_nf_compose_is_the_sole_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """NF5-3 (#88): the native compose tree is the *sole display path* -- the env
    toggle (``AGENT_WORKTREES_PICKER_NF``) and the render() fallback are retired.
    PickerScreen always composes its segment/region widgets, regardless of the
    now-ignored env, and the ``_nf_enabled`` attribute is gone. (``render()``
    survives only as the deterministic capture seam -- see capture.py.)"""
    from worktree_manager.production_picker.picker_tui.engine import _PickerSegment
    src = _fixture_source()

    async def _composes() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            assert not hasattr(scr, "_nf_enabled")   # toggle retired
            assert len(scr.query(_PickerSegment)) > 0

    # Env unset -> composed.
    monkeypatch.delenv("AGENT_WORKTREES_PICKER_NF", raising=False)
    asyncio.run(_composes())
    # The retired opt-out no longer forces the monolith: still composed.
    for ignored in ("0", "false", "off", "no", "1"):
        monkeypatch.setenv("AGENT_WORKTREES_PICKER_NF", ignored)
        asyncio.run(_composes())


def test_nf_focus_bridge_tab_moves_between_regions(monkeypatch: pytest.MonkeyPatch) -> None:
    """NF3 (#88): with the toggle on, the chrome + data regions are focusable
    widgets. Native Tab cycles through them via ``region_heads``, and native
    focus stays mirrored onto whatever region ``sel`` names (the focus bridge)."""
    from worktree_manager.production_picker.picker_tui.engine import _FocusRegion
    monkeypatch.setenv("AGENT_WORKTREES_PICKER_NF", "1")
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()

            def zone_widget() -> str:
                return scr._widget_for_zone(scr.sel[0])

            # Initial focus mirrors the default sel's region.
            assert isinstance(app.focused, _FocusRegion)
            assert app.focused.id == zone_widget()

            # Tab cycles through every region head; focus tracks sel each step.
            seen = set()
            for _ in range(len(cast(Callable[[], list[tuple[str, int]]], scr.region_heads)()) + 1):
                assert app.focused.id == zone_widget(), (scr.sel, app.focused.id)
                seen.add(scr.sel[0])
                await pilot.press("tab")
                await pilot.pause()
            # Every region-head zone was visited and focus never desynced.
            head_zones = {h[0] for h in cast(Callable[[], list[tuple[str, int]]], scr.region_heads)()}
            assert head_zones <= seen

    asyncio.run(run())


def test_size_mb_handles_non_hex_id() -> None:
    """NF5 parity (#88): the cleanup pseudo-size ``_size_mb`` must never raise on
    a non-hex ``id4``. Real/demo worktree suffixes are hex (kept byte-identical
    here), but the compose/NF path renders the maintenance size counter eagerly
    over *any* id (test fixtures use non-hex ids like 'cl00'), so a bad parse
    would crash the toggle-ON maintenance pivot."""
    from worktree_manager.production_picker.picker_tui.engine import _size_mb
    # Hex ids keep the exact historical value (120 + int(id,16) % 300).
    size_mb = cast(Callable[[dict[str, str]], int], _size_mb)
    assert size_mb({"id4": "aaaa"}) == 120 + (0xAAAA % 300)
    assert size_mb({"id4": "00ff"}) == 120 + (0x00FF % 300)
    # Non-hex ids return a stable in-range pseudo-size instead of raising.
    for bad in ("cl00", "un00", "zzzz", ""):
        v = size_mb({"id4": bad})
        assert 120 <= v < 420
    # Deterministic: same id -> same size.
    assert size_mb({"id4": "cl00"}) == size_mb({"id4": "cl00"})


def test_native_list_body_mounts_and_navigates(monkeypatch: pytest.MonkeyPatch) -> None:
    """NF5-5 (#88): the data body is a native OptionList (`_PickerNativeData`).

    Its data rows are selectable options (column/section header rows are
    disabled), Tab lands focus on it, and native up/down move the cursor --
    mirrored into the engine's `sel`.
    """
    from worktree_manager.production_picker.picker_tui.engine import _PickerNativeData
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            nl = scr.query_one("#nf-body-data", _PickerNativeData)
            assert isinstance(nl, _PickerNativeData)
            # Data rows are selectable options; header/section rows are disabled.
            l_stops = [s for s in nl._stops if s and s[0] == "L"]
            assert l_stops
            # Tab into the data region focuses the native list, landing sel on a
            # data row.
            for _ in range(len(cast(Callable[[], list[tuple[str, int]]], scr.region_heads)()) + 1):
                await pilot.press("tab")
                await pilot.pause()
                if app.focused is nl:
                    break
            assert app.focused is nl
            assert scr.sel[0] == "L"
            base = scr.sel[1]
            # Native down/up move the OptionList cursor + mirror into sel.
            await pilot.press("down")
            await pilot.pause()
            assert scr.sel == ("L", base + 1)
            await pilot.press("up")
            await pilot.pause()
            assert scr.sel == ("L", base)

    asyncio.run(run())


def test_native_list_multiselect_and_activation(monkeypatch: pytest.MonkeyPatch) -> None:
    """NF5-5 (#88): under the native OptionList body, the manual model still owns
    multi-select + activation (routed through on_key for non-navigation keys):
    Space toggles the focused row's multi-select, Shift+Down range-selects, and
    Enter activates the row (opens its submenu)."""
    from worktree_manager.production_picker.picker_tui.engine import SubMenuScreen
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            nl = scr.query_one("#nf-body-data", _PickerNativeData)
            for _ in range(len(cast(Callable[[], list[tuple[str, int]]], scr.region_heads)()) + 1):
                await pilot.press("tab")
                await pilot.pause()
                if app.focused is nl:
                    break
            assert scr.sel[0] == "L"
            selection = cast(ListSelection, scr.wt_sel)
            assert not selection
            # Space toggles the focused row into the multi-select set.
            await pilot.press("space")
            await pilot.pause()
            assert len(selection) == 1
            # Shift+Down extends the range.
            await pilot.press("shift+down")
            await pilot.pause()
            assert len(selection) == 2
            # Enter activates the (single) focused row -> submenu.
            selection.clear()
            scr.sel = ("L", 0)
            scr.refresh()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert any(isinstance(s, SubMenuScreen) for s in app.screen_stack)

    asyncio.run(run())


def _local_picker_index(screen: PickerScreen) -> int:
    return cast(Callable[[], int], screen.local_index)()


def _visible_worktree_records(screen: PickerScreen) -> list[_Record]:
    return cast(Callable[[], list[_Record]], screen._wt_visible_records)()


async def _focus_wt_list(app: PickerApp, pilot: _PickerPilot, scr: PickerScreen) -> _PickerNativeData:
    """Shared test helper: Tab until the native Worktrees list body has focus,
    landing ``scr.sel`` in the ``"L"`` zone."""
    nl = scr.query_one("#nf-body-data", _PickerNativeData)
    for _ in range(len(cast(Callable[[], list[tuple[str, int]]], scr.region_heads)()) + 1):
        await pilot.press("tab")
        await pilot.pause()
        if app.focused is nl:
            break
    return nl


def test_wt_row_always_visible_covers_every_live_signal() -> None:
    """PR #2911 review: the record-shape-contract predicate must recognize
    EVERY live-session signal ``_state()``/``_sess()`` treat as ACTIVE, not
    just a subset -- a row live only via one of the less-common signals
    (e.g. ``session_bound_live``, the cache path in test_picker_cache.py)
    must still survive a non-matching filter query."""
    for field in ("mux_live", "session_lock_live", "session_bound_live",
                  "session_bridge_live", "session_ahp_live",
                  "execution_leg_live", "session_bare_orphan"):
        assert derive.wt_row_always_visible({field: True}) is True
    assert derive.wt_row_always_visible({}) is False
    assert derive.wt_row_always_visible({"mux_live": False}) is False


def test_wt_row_always_visible_covers_classified_active_state() -> None:
    """PR #2911 review: a row can classify ``state == "ACTIVE"`` (e.g. a
    canonical raw ``state: "active"``) with none of the live-signal booleans
    set -- the Active section's trustworthiness is this predicate's whole
    point, not just its literal live-signal subset."""
    assert derive.wt_row_always_visible({"state": "ACTIVE"}) is True
    assert derive.wt_row_always_visible({"state": "WIP"}) is False


def test_command_bar_filters_the_worktrees_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """#2228 Phase 4: "/" opens the command bar, typed characters narrow the
    Worktrees list by title (case-insensitive substring), and Enter commits
    the filter (leaves compose mode) without activating a row -- the native
    OptionList's own Enter binding must NOT fire while composing (it would
    otherwise open the focused row's submenu instead)."""
    from worktree_manager.production_picker.picker_tui.engine import SubMenuScreen
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            assert len(_visible_worktree_records(scr)) == 3
            await _focus_wt_list(app, pilot, scr)
            await pilot.press("/")
            await pilot.pause()
            assert scr.cmd_mode is True
            for ch in "fix":
                await pilot.press(ch)
                await pilot.pause()
            assert scr.list_view.query == "fix"
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Fix the thing"]
            await pilot.press("enter")
            await pilot.pause()
            assert scr.cmd_mode is False
            # Enter committed the filter -- it did NOT also activate the row.
            assert not any(isinstance(s, SubMenuScreen) for s in app.screen_stack)
            # The query itself survives leaving compose mode (Enter commits,
            # it doesn't clear -- only Escape clears).
            assert scr.list_view.query == "fix"
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Fix the thing"]

    asyncio.run(run())


def test_command_bar_escape_clears_filter_before_backing_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """"Esc clears the filter, then backs out" (README interaction model):
    the first Esc after a committed filter clears it and stays on the list;
    only a second Esc (nothing left to clear/collapse) reaches quit-confirm."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            await _focus_wt_list(app, pilot, scr)
            await pilot.press("/")
            for ch in "fix":
                await pilot.press(ch)
            await pilot.press("enter")
            await pilot.pause()
            assert len(_visible_worktree_records(scr)) == 1
            await pilot.press("escape")
            await pilot.pause()
            assert scr.list_view.query == ""
            assert len(_visible_worktree_records(scr)) == 3
            assert not _quit_modal_open(scr)

    asyncio.run(run())


def test_command_bar_idle_escape_preserves_focus_by_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR #2911 review: the idle-Escape filter-clear path (distinct from the
    composing-Escape path in `_dispatch_key`'s cmd_mode branch) must ALSO
    remap focus by the row's stable key -- clearing the filter re-expands
    the list, and a plain index-out-of-range check would leave `sel`
    pointing at whatever row now sits at the old index instead of the one
    actually focused."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        {"id": "anomalous-potato-win-20260627-aaaa", "title": "Alt match",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "turn_count": 1, "state": "wip"},
        {"id": "anomalous-potato-win-20260627-bbbb", "title": "Zzz match",
         "status": "active", "started_at": "2026-06-27T16:00:00",
         "turn_count": 1, "state": "wip"},
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            await _focus_wt_list(app, pilot, scr)
            await pilot.press("/")
            for ch in "zzz":
                await pilot.press(ch)
            await pilot.press("enter")
            await pilot.pause()
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Zzz match"]
            assert scr.sel == ("L", 0)
            await pilot.press("escape")
            await pilot.pause()
            assert scr.list_view.query == ""
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Alt match", "Zzz match"]
            # Zzz match moved from index 0 (filtered) to index 1 (unfiltered) --
            # focus must have followed it there, not stayed at index 0.
            focused = _visible_worktree_records(scr)[scr.sel[1]]
            assert focused["title"] == "Zzz match"

    asyncio.run(run())


def test_command_bar_never_hides_a_live_worktree(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cross-effort record-shape contract (README, Phase 4): a filter must
    never silently drop a live worktree just because its title doesn't match
    the query -- an operator mid-session on it must never see it vanish."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        {"id": "anomalous-potato-win-20260627-live", "title": "Unrelated title",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "turn_count": 3, "state": "wip",
         "mux_session": True, "mux_attached": True, "mux_clients": 1},
        {"id": "anomalous-potato-win-20260627-fixx", "title": "Fix the thing",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "turn_count": 1, "state": "wip"},
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            await _focus_wt_list(app, pilot, scr)
            await pilot.press("/")
            for ch in "fix":
                await pilot.press(ch)
            await pilot.press("enter")
            await pilot.pause()
            titles = {w["title"] for w in _visible_worktree_records(scr)}
            assert titles == {"Unrelated title", "Fix the thing"}

    asyncio.run(run())


def test_command_bar_filter_matches_state_and_status_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    """worktree-finality-and-obligations Phase 5: the "/" filter must match
    the closure-descriptor-aware derived ``state`` label (e.g. "merged") and
    the raw ``status_markers`` compact tokens (e.g. "c1" for a held claim),
    not just title/id text -- parity with what the row actually displays."""
    from worktree_manager.production_picker import prune

    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        {"id": "anomalous-potato-win-20260627-aaaa", "title": "Fix the thing",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "turn_count": 4, "state": "wip"},
        {"id": "anomalous-potato-win-20260626-cccc", "title": "Blocked wt",
         "status": "finalized", "completed_at": "2026-06-26T10:00:00",
         "started_at": "2026-06-25T10:00:00", "turn_count": 9,
         "state": "completed",
         "closure": {
             "version": prune.DESCRIPTOR_VERSION, "label": "MERGED",
             "style": "merged-blocked", "compact": "MERGED C1",
             "claims": {"held": 1}, "follow_ups": {"open": 0},
             "closure": {"final": False}, "action": {"disposition": "blocked"},
         }},
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            await _focus_wt_list(app, pilot, scr)
            # Match by derived state label, not title/id text.
            await pilot.press("/")
            for ch in "merged":
                await pilot.press(ch)
            await pilot.press("enter")
            await pilot.pause()
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Blocked wt"]
            await pilot.press("escape")
            await pilot.pause()
            # Match by the raw status_markers compact token.
            await pilot.press("/")
            for ch in "c1":
                await pilot.press(ch)
            await pilot.press("enter")
            await pilot.pause()
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Blocked wt"]

    asyncio.run(run())


def test_legend_screen_opens_on_question_mark_and_closes_on_escape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """worktree-finality-and-obligations Phase 5: "?" opens the read-only
    Legend card (state labels, compact markers, maintenance disposition) from
    any zone; Escape closes it, same as WtDetailsScreen/QuitConfirmScreen."""
    from worktree_manager.production_picker.picker_tui.engine_legend import (
        LegendScreen,
    )

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            await pilot.press("?")
            await pilot.pause()
            legend = next(
                s for s in scr.app.screen_stack if isinstance(s, LegendScreen))
            body = legend._body().plain
            # State-label legend, not row-specific: every canonical state the
            # Worktrees list can render is explained, using the SAME labels
            # C_STATE/derive._STATE_LABEL already key colors/text off.
            for label in ("ACTIVE", "DIRTY", "WIP", "FINAL", "MERGED",
                          "UNUSED", "CONVO", "ORPHAN", "GONE"):
                assert label in body
            # Compact marker vocabulary + maintenance disposition chips.
            assert "C<N>" in body and "F<N>" in body
            assert "U*" in body and "OC*" in body
            assert "SAFE" in body and "REVIEW" in body and "UNSAFE" in body
            await pilot.press("escape")
            await pilot.pause()
            assert not any(
                isinstance(s, LegendScreen) for s in scr.app.screen_stack)

    asyncio.run(run())


def test_command_bar_filter_never_narrows_list_records_or_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #2911 review: the filter/sort narrowing must apply ONLY to the
    render/navigation view (`current_list_visible`/`_wt_visible_records`) --
    `list_records()` (and everything built on it: selection reconciliation,
    cleanup/sync scope, action menus) must keep seeing the FULL unfiltered
    set. A worktree selected before typing a non-matching query must not be
    silently dropped from `wt_sel` by a reload/reconcile pass just because
    it's currently hidden by the filter."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            nl = await _focus_wt_list(app, pilot, scr)
            # Select "Old idle wt" (a Recent-section row not matched by "fix").
            list_records = cast(Callable[[], list[_Record]], scr.list_records)
            idx = next(i for i, w in enumerate(list_records())
                       if w["title"] == "Old idle wt")
            key = cast(Callable[[_Record], str | None], scr._row_key)(list_records()[idx])
            assert key is not None
            selection = cast(ListSelection, scr.wt_sel)
            selection.toggle(key)
            assert len(selection) == 1
            await pilot.press("/")
            for ch in "fix":
                await pilot.press(ch)
            await pilot.press("enter")
            await pilot.pause()
            # The full set is unaffected by the filter...
            assert len(list_records()) == 3
            # ...and the reload-time reconciliation pass (#2258 P3-7) must not
            # drop the selection just because its row is currently hidden.
            cast(Callable[[], None], scr._reconcile_wt_sel)()
            assert len(selection) == 1
            _ = nl

    asyncio.run(run())


def test_command_bar_space_toggles_the_visible_row_not_a_full_list_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #2911 review: `Space` (``_toggle_wt``) receives a VISIBLE-list
    index (``sel[1]``) -- it must resolve that index against
    ``_wt_visible_records()``, not the full ``list_records()``, or a filter
    that reorders the index space would toggle the WRONG row."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            await _focus_wt_list(app, pilot, scr)
            await pilot.press("/")
            for ch in "fix":
                await pilot.press(ch)
            await pilot.press("enter")
            await pilot.pause()
            # Only "Fix the thing" is visible now, at visible-index 0.
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Fix the thing"]
            scr.sel = ("L", 0)
            await pilot.press("space")
            await pilot.pause()
            row_key = cast(Callable[[_Record], str | None], scr._row_key)
            selected = [w for w in cast(Callable[[], list[_Record]], scr.list_records)()
                        if row_key(w) in scr.wt_sel.ids]
            assert [w["title"] for w in selected] == ["Fix the thing"]
            # And _selected_record() (Enter's per-row target) must agree.
            focused = cast(Callable[[], _Record | None], scr._selected_record)()
            assert focused is not None
            assert focused["title"] == "Fix the thing"

    asyncio.run(run())


def test_command_bar_owns_ctrl_arrow_keys_while_composing(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR #2911 review: ``BINDING_KEYS`` (Ctrl+Left/Right, the machine-switch
    shortcut) was checked before ``cmd_mode``, so it still bubbled to
    Textual's own binding system while composing -- switching the machine
    tab mid-query instead of the key landing in the command bar. The
    composing check must run first everywhere ``BINDING_KEYS``/native-key
    bubbling is checked."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            await _focus_wt_list(app, pilot, scr)
            await pilot.press("/")
            machine_idx_before = scr.machine_idx
            await pilot.press("ctrl+left")
            await pilot.pause()
            assert scr.cmd_mode is True
            assert scr.machine_idx == machine_idx_before

    asyncio.run(run())


def test_command_bar_sort_cycles_worktrees_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """"s" cycles the Worktrees list's sort key (#2228 Phase 4). The fixture's
    Active section holds one row, so this exercises the Recent section (two
    rows sorted by age by default; alpha by title once cycled)."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        {"id": "anomalous-potato-win-20260620-bbbb", "title": "Zeta idle",
         "status": "active", "started_at": "2026-06-20T10:00:00",
         "turn_count": 0, "state": "unused"},
        {"id": "anomalous-potato-win-20260619-cccc", "title": "Alpha idle",
         "status": "active", "started_at": "2026-06-19T10:00:00",
         "turn_count": 0, "state": "unused"},
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            # Default (age): most-recent-first -> Zeta (newer) before Alpha.
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Zeta idle", "Alpha idle"]
            await _focus_wt_list(app, pilot, scr)
            await pilot.press("s")
            await pilot.pause()
            assert scr.list_view.sort_label(derive.WT_SORT_KEYS) == "title"
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Alpha idle", "Zeta idle"]

    asyncio.run(run())


def test_command_bar_sort_cycle_preserves_focus_and_anchor(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR #2911 review: cycling the sort key reorders the rows, so a
    focused/anchored row's numeric INDEX would otherwise point at a
    different row after the reorder. `s` must remap `sel`/`last_l`/
    `wt_anchor` by the row's stable key, not leave them as stale indices."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        {"id": "anomalous-potato-win-20260620-bbbb", "title": "Zeta idle",
         "status": "active", "started_at": "2026-06-20T10:00:00",
         "turn_count": 0, "state": "unused"},
        {"id": "anomalous-potato-win-20260619-cccc", "title": "Alpha idle",
         "status": "active", "started_at": "2026-06-19T10:00:00",
         "turn_count": 0, "state": "unused"},
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            # Default (age) order: Zeta (index 0), Alpha (index 1). Focus and
            # anchor Zeta -- it will move to index 1 once sorted by title.
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Zeta idle", "Alpha idle"]
            scr.sel = ("L", 0)
            scr.wt_anchor = 0
            scr.refresh()
            await pilot.pause()
            await _focus_wt_list(app, pilot, scr)
            scr.sel = ("L", 0)
            scr.wt_anchor = 0
            await pilot.press("s")
            await pilot.pause()
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Alpha idle", "Zeta idle"]
            focused = _visible_worktree_records(scr)[scr.sel[1]]
            assert focused["title"] == "Zeta idle"
            assert scr.last_l == scr.sel[1]
            assert _visible_worktree_records(scr)[scr.wt_anchor]["title"] == "Zeta idle"

    asyncio.run(run())


def test_command_bar_sort_cycle_remaps_last_l_from_outside_the_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #2911 review follow-up: ``last_l`` (the Tab-out/in remembered row)
    must remap by stable key even when focus is NOT currently on the list
    (e.g. on a machine/button row) when ``s`` cycles the sort -- it was
    previously only refreshed inside the "focus is in the list" branch."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        {"id": "anomalous-potato-win-20260620-bbbb", "title": "Zeta idle",
         "status": "active", "started_at": "2026-06-20T10:00:00",
         "turn_count": 0, "state": "unused"},
        {"id": "anomalous-potato-win-20260619-cccc", "title": "Alpha idle",
         "status": "active", "started_at": "2026-06-19T10:00:00",
         "turn_count": 0, "state": "unused"},
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            # Zeta remembered as the last-focused row, but focus is now on
            # the machine row -- not "L" -- when the sort cycles.
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Zeta idle", "Alpha idle"]
            scr.last_l = 0
            scr.sel = ("M", 0)
            scr.refresh()
            await pilot.pause()
            scr._dispatch_key("s")
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Alpha idle", "Zeta idle"]
            assert _visible_worktree_records(scr)[scr.last_l]["title"] == "Zeta idle"

    asyncio.run(run())


def test_command_bar_filter_preserves_focused_row_by_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR #2911 review follow-up: typing into the filter reorders/shrinks the
    list, so a focused row's numeric index can end up pointing at a
    DIFFERENT row that happens to now sit at the same position. Focus must
    follow the row's stable key, not the stale index."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        {"id": "anomalous-potato-win-20260627-aaaa", "title": "Alt match",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "turn_count": 1, "state": "wip"},
        {"id": "anomalous-potato-win-20260627-bbbb", "title": "Zzz match",
         "status": "active", "started_at": "2026-06-27T16:00:00",
         "turn_count": 1, "state": "wip"},
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            # Both are Active (state wip), age order -> Alt match (0), Zzz
            # match (1). Focus Zzz match (index 1).
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Alt match", "Zzz match"]
            await _focus_wt_list(app, pilot, scr)
            scr.sel = ("L", 1)
            scr.refresh()
            await pilot.pause()
            await pilot.press("/")
            # "match" keeps both rows, but "zzz" narrows to Zzz match alone --
            # exercising the id-based remap without ever hitting the
            # index-out-of-range fallback.
            for ch in "zzz":
                await pilot.press(ch)
                await pilot.pause()
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Zzz match"]
            focused = _visible_worktree_records(scr)[scr.sel[1]]
            assert focused["title"] == "Zzz match"

    asyncio.run(run())


def test_command_bar_filter_lands_at_equivalent_index_when_row_vanishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #2911 review: when the focused row itself is filtered OUT (not
    merely moved), focus lands at the equivalent index in the shrunk list
    -- Phase 3's own rule for a deleted row ("focus stays at the equivalent
    index") -- rather than either a stale index naming a different row, or
    jumping off the list entirely while rows still remain."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        {"id": "anomalous-potato-win-20260627-aaaa", "title": "Alt row",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "turn_count": 1, "state": "wip"},
        {"id": "anomalous-potato-win-20260627-bbbb", "title": "Fix row",
         "status": "active", "started_at": "2026-06-27T16:00:00",
         "turn_count": 1, "state": "wip"},
        {"id": "anomalous-potato-win-20260627-cccc", "title": "Fix again",
         "status": "active", "started_at": "2026-06-27T15:00:00",
         "turn_count": 1, "state": "wip"},
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Alt row", "Fix row", "Fix again"]
            await _focus_wt_list(app, pilot, scr)
            scr.sel = ("L", 0)  # focused on "Alt row"
            scr.refresh()
            await pilot.pause()
            await pilot.press("/")
            for ch in "fix":
                await pilot.press(ch)
                await pilot.pause()
            # "Alt row" is filtered OUT entirely -- the equivalent index (0)
            # in the shrunk two-row list is "Fix row", not a reset off the list.
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Fix row", "Fix again"]
            assert scr.sel == ("L", 0)
            assert _visible_worktree_records(scr)[scr.sel[1]]["title"] == "Fix row"

    asyncio.run(run())


def test_command_bar_last_l_clamps_to_equivalent_index_when_row_vanishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #2911 review follow-up: when the REMEMBERED (last_l, Tab-out/in)
    row is filtered out entirely, it must clamp to the equivalent index in
    the shrunk visible list -- not reset to 0 regardless of where it was."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        {"id": "anomalous-potato-win-20260627-aaaa", "title": "Fix first",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "turn_count": 1, "state": "wip"},
        {"id": "anomalous-potato-win-20260627-bbbb", "title": "Alt row",
         "status": "active", "started_at": "2026-06-27T16:30:00",
         "turn_count": 1, "state": "wip"},
        {"id": "anomalous-potato-win-20260627-cccc", "title": "Fix third",
         "status": "active", "started_at": "2026-06-27T16:00:00",
         "turn_count": 1, "state": "wip"},
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Fix first", "Alt row", "Fix third"]
            # Remember "Alt row" (index 1) as last_l without it being focused.
            scr.last_l = 1
            await _focus_wt_list(app, pilot, scr)
            scr.sel = ("M", 0)
            scr.refresh()
            await pilot.pause()
            await pilot.press("/")
            for ch in "fix":
                await pilot.press(ch)
                await pilot.pause()
            # "Alt row" is filtered out -- the shrunk two-row list's
            # equivalent index (clamped 1) is "Fix third", not index 0.
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Fix first", "Fix third"]
            assert _visible_worktree_records(scr)[scr.last_l]["title"] == "Fix third"

    asyncio.run(run())


def test_command_bar_anchor_clamps_to_equivalent_index_when_row_vanishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #2911 review: when the ANCHORED row (wt_anchor, the Shift+arrow
    range-select origin) is filtered out entirely, it must clamp to the
    equivalent index -- not drop to None, which would silently re-seed the
    range from current focus on the next Shift+arrow (changing the
    selected range unexpectedly)."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        {"id": "anomalous-potato-win-20260627-aaaa", "title": "Fix first",
         "status": "active", "started_at": "2026-06-27T17:00:00",
         "turn_count": 1, "state": "wip"},
        {"id": "anomalous-potato-win-20260627-bbbb", "title": "Alt row",
         "status": "active", "started_at": "2026-06-27T16:30:00",
         "turn_count": 1, "state": "wip"},
        {"id": "anomalous-potato-win-20260627-cccc", "title": "Fix third",
         "status": "active", "started_at": "2026-06-27T16:00:00",
         "turn_count": 1, "state": "wip"},
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Fix first", "Alt row", "Fix third"]
            scr.wt_anchor = 1   # "Alt row"
            await _focus_wt_list(app, pilot, scr)
            scr.sel = ("M", 0)
            scr.refresh()
            await pilot.pause()
            await pilot.press("/")
            for ch in "fix":
                await pilot.press(ch)
                await pilot.pause()
            assert [w["title"] for w in _visible_worktree_records(scr)] == ["Fix first", "Fix third"]
            assert scr.wt_anchor is not None
            assert _visible_worktree_records(scr)[scr.wt_anchor]["title"] == "Fix third"

    asyncio.run(run())


def test_command_bar_appends_named_printable_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR #2911 review: a NAMED printable key token (Textual's "slash" for
    "/" is the one this module already documents) must still land in the
    query -- the composer must not silently drop any printable character
    just because its Textual key NAME isn't a bare one-character string."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            await pilot.pause()
            await _focus_wt_list(app, pilot, scr)
            await pilot.press("/")
            # A second literal "/" while composing: Textual delivers it as
            # the named "slash" token, not a bare "/" key -- must still
            # append via event.character, not be silently dropped.
            scr._dispatch_key("slash", "/")
            assert scr.list_view.query == "/"

    asyncio.run(run())


def test_describe_status_marker_expands_known_tokens() -> None:
    """Bug-fix phase: raw ``status_markers`` wire tokens must expand to a
    short human phrase for rendering (derive.py's ``status_markers`` string
    itself stays the compact wire format; only the tile's render layer
    prettifies it)."""
    assert derive.describe_status_marker("C1") == ("1 held claim", False)
    assert derive.describe_status_marker("C3") == ("3 held claims", False)
    assert derive.describe_status_marker("F1") == ("1 follow-up", False)
    assert derive.describe_status_marker("F2") == ("2 follow-ups", False)
    assert derive.describe_status_marker("U*") == ("merge unconfirmed", True)
    assert derive.describe_status_marker("OC*") == ("claims unconfirmed", True)
    # An unrecognized future token degrades to itself, still flagged a
    # warning if it carries the unconfirmed-fact ``*`` suffix.
    assert derive.describe_status_marker("NEW*") == ("NEW*", True)
    assert derive.describe_status_marker("NEW") == ("NEW", False)


def test_describe_status_marker_handles_oversized_numeric_token() -> None:
    """PR #2897 review: ``compact`` (the source of these tokens) is only
    validated as a ``str`` by ``prune.interpret_descriptor_payload`` -- a
    malformed/remote descriptor could hand a ``C``/``F`` token an absurdly
    long digit run. The numeric suffix is length-bounded before conversion
    (not just wrapped in a ``try``/``except``), so an over-length run
    degrades to the verbatim fallback on every supported Python version, not
    only on 3.11+ where ``int()`` itself would raise."""
    huge = "C" + "9" * 5000
    text, is_warn = derive.describe_status_marker(huge)
    assert text == huge
    assert is_warn is False


def test_truncate_text_is_cell_width_aware() -> None:
    """PR #2897 review: budgeting must measure DISPLAY cells, not characters
    -- a double-width character (e.g. a wide CJK glyph, counted as 2 cells by
    a real terminal) must not be undercounted, or the asset-priority
    guarantee in ``status_line_segments`` silently breaks for any wide
    fallback asset-hint code."""
    # "界" is a double-width character: 2 of them are 4 cells, not 2.
    assert derive.truncate_text("界界界", 4) == "界…"
    assert derive.truncate_text("abcdef", 4) == "abc…"
    # No truncation needed -- returned as-is either way.
    assert derive.truncate_text("ab", 4) == "ab"
    from rich.cells import cell_len
    # A 1-cell budget that can't even fit a double-width first character must
    # still respect the budget (review follow-up) -- degrade to the ellipsis
    # (itself exactly 1 cell) rather than returning 2 cells' worth.
    assert cell_len(derive.truncate_text("界界", 1)) <= 1
    assert derive.truncate_text("abc", 1) == "a"
    assert derive.truncate_text("x", 0) == ""


def test_status_line_segments_reserve_wide_asset_width_correctly() -> None:
    """PR #2897 review: a wide-character asset-hint fallback code (e.g. an
    unrecognized resource ``kind`` whose 4-char fallback code happens to be
    double-width) must still get its FULL display width reserved -- a
    ``len()``-based reservation would undercount it and let the marker text
    truncate it away anyway, defeating the asset-priority guarantee."""
    segs = derive.status_line_segments("C1 U* OC*", ["界界界界"], 0, 10)
    rendered = "".join(t for t, _ in segs)
    assert "界界界界" in rendered
    from rich.cells import cell_len
    assert cell_len(rendered) <= 10


def test_native_list_sticky_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """NF5-5 (#88): the native list pins the current section header above the list
    once that section's own header row has scrolled off the top; it is hidden at
    the top of the list, so the unscrolled layout (and grid parity) is unchanged."""
    import datetime
    import types

    from worktree_manager.production_picker.picker_tui import derive
    from worktree_manager.production_picker.picker_tui.engine import _PickerStickyHeader

    def _tall_src() -> types.SimpleNamespace:
        derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
        local = ("anomalous-potato", "Win")
        raws = [{"id": f"anomalous-potato-win-2026062{i % 9}-r{i:02d}",
                 "title": f"Row {i}", "status": "active",
                 "started_at": "2026-06-27T17:00:00", "turn_count": i,
                 "state": "active" if i % 2 else "wip"} for i in range(20)]
        s = types.SimpleNamespace()
        s.LOCAL = local
        s.LOCAL_LABEL = "lc"
        s.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
        s.bucket = derive.bucket
        s.for_machine = derive.for_machine
        s.load = lambda: [derive.norm(w, *local) for w in raws]
        return s

    async def run() -> None:
        app = PickerApp(_tall_src(), live=False)
        async with app.run_test(size=(118, 16)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            scr.sel = ("L", 0)
            scr.refresh()
            await pilot.pause()
            st = scr.query_one("#nf-body-sticky", _PickerStickyHeader)
            nl = scr.query_one("#nf-body-data", _PickerNativeData)
            # At the top: the sticky header is hidden (no extra row).
            assert st.display is False
            # Scroll down into the section's rows; the header pins.
            nl.focus()
            await pilot.pause()
            for _ in range(10):
                await pilot.press("down")
            await pilot.pause()
            assert int(nl.scroll_offset.y) > 0
            assert st.display is True
            assert "──" in st._section_line.plain   # a section rule is pinned

    asyncio.run(run())


def test_native_list_sticky_no_reflow_flicker(monkeypatch: pytest.MonkeyPatch) -> None:
    """#169: once the native list is scrolled, the sticky column-header +
    section-band region stays present at a CONSTANT height across section
    boundaries -- it must not collapse (display False) when a section header
    reaches the top and re-appear a row later, because that toggle reflowed
    the OptionList and read as a flicker. It is hidden only at the very top
    (unscrolled), so grid parity is unchanged."""
    import datetime
    import types

    from worktree_manager.production_picker.picker_tui import derive
    from worktree_manager.production_picker.picker_tui.engine import _PickerStickyHeader

    def _multi_section_src() -> types.SimpleNamespace:
        # Mixed statuses / ages so bucket() yields several sections (Active /
        # Recent / Completed), i.e. multiple header rows to scroll past.
        derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
        local = ("anomalous-potato", "Win")
        raws = []
        for i in range(30):
            if i % 3 == 0:
                started, status = "2026-06-27T17:00:00", "active"
            elif i % 3 == 1:
                started, status = "2026-06-20T17:00:00", "idle"
            else:
                started, status = "2026-05-01T17:00:00", "done"
            raws.append({"id": f"anomalous-potato-win-2026062{i % 9}-r{i:02d}",
                         "title": f"Row {i}", "status": status,
                         "started_at": started, "turn_count": i,
                         "state": "active" if i % 2 else "wip"})
        s = types.SimpleNamespace()
        s.LOCAL = local
        s.LOCAL_LABEL = "lc"
        s.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
        s.bucket = derive.bucket
        s.for_machine = derive.for_machine
        s.load = lambda: [derive.norm(w, *local) for w in raws]
        return s

    async def run() -> None:
        app = PickerApp(_multi_section_src(), live=False)
        async with app.run_test(size=(118, 16)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            scr.sel = ("L", 0)
            scr.refresh()
            await pilot.pause()
            st = scr.query_one("#nf-body-sticky", _PickerStickyHeader)
            nl = scr.query_one("#nf-body-data", _PickerNativeData)
            assert st.display is False   # unscrolled: hidden, no extra row
            nl.focus()
            await pilot.pause()

            # Drive the cursor all the way down one row at a time; record the
            # sticky's presence at every offset once we are scrolled.
            saw_section_at_top = False
            displays_while_scrolled = []
            for _ in range(29):
                await pilot.press("down")
                await pilot.pause()
                y = int(getattr(nl.scroll_offset, "y", 0) or 0)
                if y > 0:
                    displays_while_scrolled.append(st.display)
                    if y < len(nl._kinds) and nl._kinds[y] == "section":
                        saw_section_at_top = True

            # Arrow steps advance two-line rows and can skip a band at some
            # viewport heights. Exercise the exact native scroll boundary too.
            for index, kind in enumerate(nl._kinds):
                if kind == "section" and index > 0:
                    nl.scroll_to(y=index, animate=False)
                    await pilot.pause()
                    y = int(getattr(nl.scroll_offset, "y", 0) or 0)
                    if y > 0:
                        displays_while_scrolled.append(st.display)
                        saw_section_at_top |= y == index

            # The whole point of the repro: we actually scrolled past a section
            # header sitting at the top of the viewport...
            assert saw_section_at_top
            # ...and yet the sticky region never collapsed mid-scroll -- its
            # height is stable, so no row-reflow flicker.
            assert displays_while_scrolled
            assert all(displays_while_scrolled)

    asyncio.run(run())


def test_native_list_sticky_column_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """Phase 9 item 1 (#3307, worktrees-pivot-ux-overhaul): the column-header
    row (``ID STATE AGE ...``) pins above the list, independently of the
    current-section band, once IT has scrolled out of view -- previously only
    the section band pinned, so the column header scrolled away for good."""
    import datetime
    import types

    from worktree_manager.production_picker.picker_tui import derive
    from worktree_manager.production_picker.picker_tui.engine import _PickerStickyHeader

    def _tall_src() -> types.SimpleNamespace:
        derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
        local = ("anomalous-potato", "Win")
        raws = [{"id": f"anomalous-potato-win-2026062{i % 9}-r{i:02d}",
                 "title": f"Row {i}", "status": "active",
                 "started_at": "2026-06-27T17:00:00", "turn_count": i,
                 "state": "active" if i % 2 else "wip"} for i in range(20)]
        s = types.SimpleNamespace()
        s.LOCAL = local
        s.LOCAL_LABEL = "lc"
        s.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
        s.bucket = derive.bucket
        s.for_machine = derive.for_machine
        s.load = lambda: [derive.norm(w, *local) for w in raws]
        return s

    async def run() -> None:
        app = PickerApp(_tall_src(), live=False)
        async with app.run_test(size=(118, 16)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            scr.sel = ("L", 0)
            scr.refresh()
            await pilot.pause()
            st = scr.query_one("#nf-body-sticky", _PickerStickyHeader)
            nl = scr.query_one("#nf-body-data", _PickerNativeData)
            assert nl._colhdr_index is not None   # the pivot has a column header
            nl.focus()
            await pilot.pause()
            for _ in range(10):
                await pilot.press("down")
            await pilot.pause()
            assert int(nl.scroll_offset.y) > nl._colhdr_index
            assert st.display is True
            assert st._colhdr_line is not None
            assert "STATE" in st._colhdr_line.plain
            # The section band pins independently, in the SECOND row.
            assert st._section_line is not None
            assert "──" in st._section_line.plain

    asyncio.run(run())


def test_native_list_focus_top_row_forces_scroll_home(monkeypatch: pytest.MonkeyPatch) -> None:
    """Phase 9 item 1 (#3307): moving focus back to the list's topmost row
    force-scrolls the viewport all the way to the top, so the pinned
    column-header/section rows are no longer needed and disappear -- not only
    the minimal scroll Textual's own ``scroll_to_highlight`` performs (which
    used to leave the header hidden until a mouse-wheel scroll went further)."""
    import datetime
    import types

    from worktree_manager.production_picker.picker_tui import derive
    from worktree_manager.production_picker.picker_tui.engine import _PickerStickyHeader

    def _tall_src() -> types.SimpleNamespace:
        derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
        local = ("anomalous-potato", "Win")
        raws = [{"id": f"anomalous-potato-win-2026062{i % 9}-r{i:02d}",
                 "title": f"Row {i}", "status": "active",
                 "started_at": "2026-06-27T17:00:00", "turn_count": i,
                 "state": "active" if i % 2 else "wip"} for i in range(20)]
        s = types.SimpleNamespace()
        s.LOCAL = local
        s.LOCAL_LABEL = "lc"
        s.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
        s.bucket = derive.bucket
        s.for_machine = derive.for_machine
        s.load = lambda: [derive.norm(w, *local) for w in raws]
        return s

    async def run() -> None:
        app = PickerApp(_tall_src(), live=False)
        async with app.run_test(size=(118, 16)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _local_picker_index(scr)
            scr.sel = ("L", 0)
            scr.refresh()
            await pilot.pause()
            st = scr.query_one("#nf-body-sticky", _PickerStickyHeader)
            nl = scr.query_one("#nf-body-data", _PickerNativeData)
            nl.focus()
            await pilot.pause()
            for _ in range(10):
                await pilot.press("down")
            await pilot.pause()
            # Scrolled: the pin is showing.
            assert int(nl.scroll_offset.y) > 0
            assert st.display is True
            # Arrow all the way back up to the very first row.
            for _ in range(10):
                await pilot.press("up")
            await pilot.pause()
            # Force-scrolled all the way home, not just enough to see that row.
            assert int(nl.scroll_offset.y) == 0
            assert st.display is False

    asyncio.run(run())


def test_native_list_scroll_survives_same_pivot_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scroll-reset-on-repaint (context-handoff bug #4): a same-pivot data
    rebuild -- e.g. the cosmetic live-pulse tick (`pulse` is part of
    ``_PickerNativeData._signature()``) -- must NOT jump the scrolled list back
    to the top. ``OptionList.clear_options()`` unconditionally zeroes
    ``scroll_y``, so every full ``_rebuild()`` used to discard the operator's
    scroll position even when nothing about the visible pivot/tab/machine
    changed."""
    import datetime
    import types

    from worktree_manager.production_picker.picker_tui import derive

    def _multi_section_src() -> types.SimpleNamespace:
        derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
        local = ("anomalous-potato", "Win")
        raws = []
        for i in range(30):
            if i % 3 == 0:
                started, status = "2026-06-27T17:00:00", "active"
            elif i % 3 == 1:
                started, status = "2026-06-20T17:00:00", "idle"
            else:
                started, status = "2026-05-01T17:00:00", "done"
            raws.append({"id": f"anomalous-potato-win-2026062{i % 9}-r{i:02d}",
                         "title": f"Row {i}", "status": status,
                         "started_at": started, "turn_count": i,
                         "state": "active" if i % 2 else "wip"})
        s = types.SimpleNamespace()
        s.LOCAL = local
        s.LOCAL_LABEL = "lc"
        s.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
        s.bucket = derive.bucket
        s.for_machine = derive.for_machine
        s.load = lambda: [derive.norm(w, *local) for w in raws]
        return s

    async def run() -> None:
        app = PickerApp(_multi_section_src(), live=False)
        async with app.run_test(size=(118, 16)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            scr.sel = ("L", 0)
            scr.refresh()
            await pilot.pause()
            nl = scr.query_one("#nf-body-data", _PickerNativeData)
            nl.focus()
            await pilot.pause()

            for _ in range(15):
                await pilot.press("down")
                await pilot.pause()
            y_before = int(getattr(nl.scroll_offset, "y", 0) or 0)
            assert y_before > 0   # actually scrolled -- the repro precondition

            # Same pivot/tab/machine, only the cosmetic pulse flips (mirrors the
            # real ~0.5-2.5s live tick, #2019 `_tick`) -- must be a no-op full
            # rebuild that preserves the scroll offset.
            scr.pulse = 1 - scr.pulse
            nl.refresh_data()
            await pilot.pause()
            assert int(getattr(nl.scroll_offset, "y", 0) or 0) == y_before

    asyncio.run(run())


def _fixture_local_index(scr: PickerScreen) -> int:
    return cast(Callable[[], int], scr.local_index)()


def _fixture_list_records(scr: PickerScreen) -> list[_Record]:
    return cast(Callable[[], list[_Record]], scr.list_records)()


def test_native_list_mouse_wheel_scroll_survives_pulse_tick_while_cursor_unmoved() -> None:
    """Follow-up to a live report: arrow down to the bottom of the list, then
    scroll UP with the mouse wheel WITHOUT moving the cursor away from the
    bottom row -- a subsequent same-pivot rebuild (the periodic live-pulse
    tick, exactly like the sibling test above) must not snap the scroll
    position back down to the cursor's row. ``clear_options()`` unconditionally
    resets ``highlighted`` to ``None``; re-establishing it in ``_rebuild()``
    used to go through the normal (scrolling) path even when the cursor's
    logical row hadn't actually changed, discarding a scroll the operator made
    independently of focus. Scroll must only jump to follow a GENUINE focus
    move (arrow keys/click changing ``sel``), never an incidental cursor
    re-sync after an unrelated rebuild."""
    import datetime
    import types

    from worktree_manager.production_picker.picker_tui import derive

    def _multi_section_src() -> types.SimpleNamespace:
        derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
        local = ("anomalous-potato", "Win")
        raws = []
        for i in range(30):
            if i % 3 == 0:
                started, status = "2026-06-27T17:00:00", "active"
            elif i % 3 == 1:
                started, status = "2026-06-20T17:00:00", "idle"
            else:
                started, status = "2026-05-01T17:00:00", "done"
            raws.append({"id": f"anomalous-potato-win-2026062{i % 9}-r{i:02d}",
                         "title": f"Row {i}", "status": status,
                         "started_at": started, "turn_count": i,
                         "state": "active" if i % 2 else "wip"})
        s = types.SimpleNamespace()
        s.LOCAL = local
        s.LOCAL_LABEL = "lc"
        s.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
        s.bucket = derive.bucket
        s.for_machine = derive.for_machine
        s.load = lambda: [derive.norm(w, *local) for w in raws]
        return s

    async def run() -> None:
        app = PickerApp(_multi_section_src(), live=False)
        async with app.run_test(size=(118, 16)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            scr.sel = ("L", 0)
            scr.refresh()
            await pilot.pause()
            nl = scr.query_one("#nf-body-data", _PickerNativeData)
            nl.focus()
            await pilot.pause()

            # Arrow all the way to the bottom (a genuine focus move: scroll
            # is expected -- and required -- to follow it).
            for _ in range(29):
                await pilot.press("down")
                await pilot.pause()
            y_at_cursor = int(getattr(nl.scroll_offset, "y", 0) or 0)
            assert y_at_cursor > 0

            # Now scroll UP with the mouse wheel, independent of the cursor
            # (the cursor/``sel`` does not change -- only the viewport does).
            wheeled_y = max(0, y_at_cursor - 5)
            nl.scroll_y = wheeled_y
            await pilot.pause()
            assert int(getattr(nl.scroll_offset, "y", 0) or 0) == wheeled_y

            # A same-pivot rebuild (the cosmetic live-pulse tick) fires next,
            # exactly as it periodically does in the real app -- it must not
            # snap the viewport back down to the (unchanged) cursor row.
            scr.pulse = 1 - scr.pulse
            nl.refresh_data()
            await pilot.pause()
            assert int(getattr(nl.scroll_offset, "y", 0) or 0) == wheeled_y

    asyncio.run(run())


def test_live_column_repaints_when_async_mux_reconcile_lands() -> None:
    """Render-perf follow-up (#3307, 2026-09-30 operator report): "this column
    shows PROC, even for MUX sessions, suggesting mux-detection isn't
    working". Root cause was never mux *detection* (the reconcile CLI already
    reports ``mux_attached`` correctly) but STALENESS: the cache-only first
    paint renders before the async Group C mux reconcile lands, so a
    genuinely-live row starts out ``PROC`` (from ``session_bound_live`` alone)
    and, since mux attachment doesn't change ``state`` (both collapse to
    ACTIVE) or any other field ``_PickerNativeData._signature()`` fingerprinted,
    the later correction to ``MUX(1)`` never triggered a rebuild -- the row
    stayed stuck on its stale first-paint glyph indefinitely. Fixed by adding
    ``sess`` itself to the per-row fingerprint."""
    import datetime
    import types

    from worktree_manager.production_picker.picker_tui import derive

    def _src(raws: list[_Record]) -> types.SimpleNamespace:
        derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
        local = ("anomalous-potato", "Win")
        s = types.SimpleNamespace()
        s.LOCAL = local
        s.LOCAL_LABEL = "lc"
        s.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
        s.bucket = derive.bucket
        s.for_machine = derive.for_machine
        s.load = lambda: [derive.norm(w, *local) for w in raws]
        return s

    raw = {"id": "anomalous-potato-win-live1", "title": "Live row",
           "status": "active", "started_at": "2026-06-27T17:00:00",
           "turn_count": 4, "state": "wip", "session_bound_live": True}

    async def run() -> None:
        # First paint: the mux reconcile hasn't landed yet -- bound-live only.
        app = PickerApp(_src([dict(raw)]), live=False)
        async with app.run_test(size=(118, 20)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            await pilot.pause()
            recs = _fixture_list_records(scr)
            assert len(recs) == 1
            assert recs[0]["sess"] == "PROC"
            nl = scr.query_one("#nf-body-data", _PickerNativeData)
            idx, _rec, _li, _alt = nl._l_rows[recs[0]["selection_id"]]
            assert "PROC" in str(nl.get_option_at_index(idx).prompt)

            # The async Group C reconcile lands: mux_attached flips true, with
            # id/title/state/age_secs all UNCHANGED -- exactly what a real
            # in-place data refresh looks like.
            live_raw = dict(raw, mux_attached=True, mux_clients=1)
            scr.data = [derive.norm(live_raw, *scr.src.LOCAL)]
            scr.refresh()
            await pilot.pause()

            recs = _fixture_list_records(scr)
            assert recs[0]["sess"] == "MUX(1)"
            idx, _rec, _li, _alt = nl._l_rows[recs[0]["selection_id"]]
            assert "MUX(1)" in str(nl.get_option_at_index(idx).prompt)
            assert "PROC" not in str(nl.get_option_at_index(idx).prompt)

    asyncio.run(run())


def test_native_list_no_rowwrap_and_incremental_repaint(monkeypatch: pytest.MonkeyPatch) -> None:
    """#171 (proper fix): holding up/down must not wrap worktree rows, and each
    nav step must repaint only the changed rows (O(1)), not rebuild the list.

    Two invariants, checked with a **scrollbar present** (tall list, short
    viewport) -- the exact condition that produced the dev376 line-wrap jitter:

    1. NO ROW WRAPS. The native scrollbar is hidden, so the content width equals
       the widget width and full-width rows fit on one line. We assert every
       option occupies exactly one display line (``len(nl._lines) ==
       option_count``) at every nav step -- the transient-frame invariant the
       original byte-identity check missed.
    2. INCREMENTAL. Plain-arrow moves take the ``replace_option_prompt_at_index``
       fast path (zero full rebuilds), and the result is byte-identical to a
       full rebuild.
    """
    import datetime
    import types

    from rich.text import Text as _Text

    from worktree_manager.production_picker.picker_tui import derive
    # Freeze the 0.1s pulse tick: ``pulse`` is part of the native-list signature
    # (it drives the live ● indicator), so a tick coinciding with a keypress
    # legitimately forces a full rebuild -- pinning it keeps the incremental-path
    # assertion deterministic (the fixture is live=False).
    monkeypatch.setattr(PickerScreen, "_tick", lambda self: None)

    def _src() -> types.SimpleNamespace:
        derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
        local = ("anomalous-potato", "Win")
        raws = []
        for i in range(30):
            if i % 3 == 0:
                started, status = "2026-06-27T17:00:00", "active"
            elif i % 3 == 1:
                started, status = "2026-06-20T17:00:00", "idle"
            else:
                started, status = "2026-05-01T17:00:00", "done"
            raws.append({"id": f"anomalous-potato-win-2026062{i % 9}-r{i:02d}",
                         # a full-width-ish title so a scrollbar-shrunk content
                         # region would wrap it (the dev376 failure mode)
                         "title": f"Row {i} with a longish descriptive title here",
                         "status": status, "started_at": started,
                         "turn_count": i, "state": "active" if i % 2 else "wip"})
        s = types.SimpleNamespace()
        s.LOCAL = local
        s.LOCAL_LABEL = "lc"
        s.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
        s.bucket = derive.bucket
        s.for_machine = derive.for_machine
        s.load = lambda: [derive.norm(w, *local) for w in raws]
        return s

    def _prompts(nl: _PickerNativeData) -> list[str]:
        out = []
        for k in range(nl.option_count):
            p = nl.get_option_at_index(k).prompt
            out.append(p.plain if isinstance(p, _Text) else str(p))
        return out

    async def run() -> None:
        # Short viewport (height 14) with 30 rows -> the list scrolls, so a
        # native scrollbar WOULD appear (and shrink content) if it weren't hidden.
        app = PickerApp(_src(), live=False)
        async with app.run_test(size=(100, 14)) as pilot:
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            scr.sel = ("L", 0)
            scr.refresh()
            await pilot.pause()
            nl = scr.query_one("#nf-body-data", _PickerNativeData)
            nl.focus()
            await pilot.pause()

            # The scrollbar must be hidden: content width == widget width, so no
            # row can be re-measured narrower and wrap.
            assert nl.scrollable_content_region.width == nl.size.width

            rebuilds = {"n": 0}
            real_rebuild = nl._rebuild

            def counting_rebuild() -> None:
                rebuilds["n"] += 1
                return real_rebuild()

            monkeypatch.setattr(nl, "_rebuild", counting_rebuild)

            for _ in range(12):
                await pilot.press("down")
                await pilot.pause()
                # INVARIANT 1: every option is exactly one display line -- no wrap
                # at any step (the transient-frame check).
                assert len(nl._lines) == nl.option_count

            # INVARIANT 2: every move took the incremental fast path.
            assert rebuilds["n"] == 0
            assert len(cast(ListSelection, scr.wt_sel)) == 1

            # Byte-identical to a full rebuild at the same state.
            monkeypatch.setattr(nl, "_rebuild", real_rebuild)
            incremental = _prompts(nl)
            nl._rebuild()
            await pilot.pause()
            assert _prompts(nl) == incremental
            # ...and still no wrap after the rebuild.
            assert len(nl._lines) == nl.option_count

    asyncio.run(run())


def test_native_list_refreshes_on_same_count_content_swap() -> None:
    """PR #2911 review: a same-cardinality reload that swaps a row's content
    (title/state) must still rebuild the native list -- ``nrows`` alone can't
    see it, so the signature needs a content fingerprint too."""
    import datetime
    import types

    from worktree_manager.production_picker.picker_tui import derive

    def _src() -> types.SimpleNamespace:
        derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
        local = ("anomalous-potato", "Win")
        raws = [{"id": "anomalous-potato-win-20260627-r00", "title": "Original title",
                 "status": "idle", "started_at": "2026-06-27T17:00:00",
                 "turn_count": 0, "state": "idle"}]
        s = types.SimpleNamespace()
        s.LOCAL = local
        s.LOCAL_LABEL = "lc"
        s.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
        s.bucket = derive.bucket
        s.for_machine = derive.for_machine
        s.load = lambda: [derive.norm(w, *local) for w in raws]
        return s

    def _find_row(nl: _PickerNativeData, needle: str) -> str | None:
        for i in range(nl.option_count):
            p = nl.get_option_at_index(i).prompt
            text = p.plain if hasattr(p, "plain") else str(p)
            if needle in text:
                return text
        return None

    async def run() -> None:
        app = PickerApp(_src(), live=False)
        async with app.run_test(size=(100, 14)) as pilot:
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            scr.sel = ("L", 0)
            scr.refresh()
            await pilot.pause()
            nl = scr.query_one("#nf-body-data", _PickerNativeData)
            assert _find_row(nl, "Original title") is not None

            # Simulate a same-cardinality reload in place: the row count is
            # unchanged (still 1), but its content (title/state) is swapped --
            # exactly the case the signature's nrows-only probe used to miss.
            for rec in scr.data:
                rec["title"] = "Renamed title"
                rec["state"] = "active"
            scr.refresh()
            await pilot.pause()

            assert _find_row(nl, "Renamed title") is not None
            assert _find_row(nl, "Original title") is None

    asyncio.run(run())


def test_native_list_checkbox_click_toggles(monkeypatch: pytest.MonkeyPatch) -> None:
    """NF5-5 (#88): clicking the checkbox gutter (first cells) of a native-list
    row toggles its multi-select *without* activating it; clicking the row body
    activates (opens the submenu). The mouse multi-select the always-visible
    checkbox affords."""
    from worktree_manager.production_picker.picker_tui.engine import SubMenuScreen
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            await pilot.pause()
            nl = scr.query_one("#nf-body-data", _PickerNativeData)
            li_opt = next(i for i, s in enumerate(nl._stops)
                          if s and s[0] == "L")

            def sub() -> bool:
                return any(isinstance(s, SubMenuScreen)
                           for s in app.screen_stack)

            # Gutter click toggles multi-select on, no activation.
            await pilot.click(nl, offset=(0, li_opt))
            await pilot.pause()
            assert len(cast(ListSelection, scr.wt_sel)) == 1
            assert not sub()
            # Second gutter click toggles it back off, still no activation.
            await pilot.click(nl, offset=(0, li_opt))
            await pilot.pause()
            assert len(cast(ListSelection, scr.wt_sel)) == 0
            assert not sub()
            # A click on the row body activates it.
            await pilot.click(nl, offset=(14, li_opt))
            await pilot.pause()
            assert sub()

    asyncio.run(run())


def test_build_body_split_recomposes_monolith() -> None:
    """NF3 (#88): _build_body_split's chrome + data rows recompose build_body
    byte-for-byte for every pivot -- the untangle is a pure decomposition, so the
    monolith render path stays authoritative and byte-identical."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            await pilot.pause()
            W = 118
            for h in range(len(scr.htabs)):
                scr.htab = h
                scr.sel = cast(Callable[[], tuple[str, int]], scr.default_sel)()
                await pilot.pause()
                chrome, data = scr._build_body_split(W)
                whole = scr.build_body(W)
                got = ([vr.text.plain for vr in chrome]
                       + [vr.text.plain for vr in data])
                want = [vr.text.plain for vr in whole]
                assert got == want, f"pivot {scr.htabs[h]} split != monolith"

    asyncio.run(run())


def test_hidden_worktrees_filtered_and_toggle() -> None:
    """Bridge/system (kind=system) worktrees are hidden by default; Toggle-hidden
    reveals them, and the button appears only when there's something to reveal (#1422)."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws = [
        {"id": "anomalous-potato-win-aaaa", "title": "Real work", "status": "active",
         "started_at": "2026-06-27T17:00:00", "turn_count": 3, "state": "wip"},
        {"id": "anomalous-potato-win-ssss", "title": "daemon wt", "status": "active",
         "started_at": "2026-06-27T17:00:00", "turn_count": 0, "state": "wip",
         "kind": "system", "owner": "permanent-record"},
    ]
    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]

    recs = src.load()
    assert recs[0]["hidden"] is False
    assert recs[1]["hidden"] is True

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)):
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            # Default: the system worktree is hidden; the toggle button appears.
            ids = {r["id4"] for r in _fixture_list_records(scr)}
            assert "aaaa" in ids and "ssss" not in ids
            assert cast(Callable[[], int], scr._hidden_count)() == 1
            assert "TH" in cast(Callable[[], list[str]], scr.button_set)()
            # Activate the Toggle-hidden button (index resolved, not hardcoded --
            # Clean/Sync now share the row, #1427) -> reveal.
            scr.sel = ("BTN", 0)
            scr.btn_idx = cast(Callable[[], list[str]], scr.button_set)().index("TH")
            cast(Callable[[], None], scr._activate)()
            assert scr.show_hidden is True
            ids = {r["id4"] for r in _fixture_list_records(scr)}
            assert "ssss" in ids

    asyncio.run(run())


def test_toggle_hidden_button_absent_when_nothing_hidden() -> None:
    """With no bridge/system worktrees, the Toggle-hidden button stays off (#1422)."""
    src = _fixture_source()   # no kind=system rows

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)):
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            assert cast(Callable[[], int], scr._hidden_count)() == 0
            assert "TH" not in cast(Callable[[], list[str]], scr.button_set)()

    asyncio.run(run())


def test_bridge_and_system_hidden_and_marked_distinctly() -> None:
    """Bridge and system worktrees are both hidden by default and marked
    distinctly in the title ([bridge] vs [system]) (#1424 tracking)."""
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws: list[_Record] = [
        {"id": "anomalous-potato-win-aaaa", "title": "Real", "status": "active",
         "started_at": "2026-06-27T17:00:00", "turn_count": 3, "state": "wip"},
        {"id": "anomalous-potato-win-ssss", "title": "daemon", "status": "active",
         "started_at": "2026-06-27T17:00:00", "turn_count": 0, "state": "wip",
         "kind": "system", "owner": "permanent-record"},
        {"id": "anomalous-potato-win-bbbb", "title": "acp", "status": "active",
         "started_at": "2026-06-27T17:00:00", "turn_count": 0, "state": "wip",
         "kind": "bridge"},
    ]
    recs = {w["id"][-4:]: derive.norm(w, *local) for w in raws}
    assert recs["aaaa"]["hidden"] is False
    assert recs["ssss"]["hidden"] is True and recs["ssss"]["kind"] == "system"
    assert recs["bbbb"]["hidden"] is True and recs["bbbb"]["kind"] == "bridge"
    assert recs["ssss"]["title"].startswith("[system] ")
    assert recs["bbbb"]["title"].startswith("[bridge] ")

    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)):
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            ids = {r["id4"] for r in _fixture_list_records(scr)}
            assert "aaaa" in ids and "ssss" not in ids and "bbbb" not in ids
            assert cast(Callable[[], int], scr._hidden_count)() == 2          # bridge + system
            scr.show_hidden = True
            ids = {r["id4"] for r in _fixture_list_records(scr)}
            assert "ssss" in ids and "bbbb" in ids

    asyncio.run(run())


def test_origin_marks_drive_visibility_and_labels() -> None:
    """The two-axis interface/origin marks (#2668) drive Picker visibility and
    the type label, decoupled from ``kind``:

    - a bridge worktree an operator started via Neuron Forge (origin=user,
      interface=acp) is SHOWN by default and labelled ``[acp]`` -- symmetric
      with the NF cockpit, no longer hidden just for being a bridge;
    - a delegate bridge worktree (origin=delegate) stays hidden and is
      labelled ``[delegate]``;
    - a system worktree (origin=system) stays hidden and is labelled
      ``[system]``.
    """
    derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
    local = ("anomalous-potato", "Win")
    raws: list[_Record] = [
        # Operator-owned ACP session (Neuron Forge) -- bridge kind, but user
        # origin, so picker_hidden is False -> shown.
        {"id": "anomalous-potato-win-nfnf", "title": "forge work", "status": "active",
         "started_at": "2026-06-27T17:00:00", "turn_count": 2, "state": "wip",
         "kind": "bridge", "interface": "acp", "origin": "user",
         "picker_hidden": False},
        # Delegate ACP session -- bridge kind, delegate origin -> hidden.
        {"id": "anomalous-potato-win-dldl", "title": "delegated", "status": "active",
         "started_at": "2026-06-27T17:00:00", "turn_count": 0, "state": "wip",
         "kind": "bridge", "interface": "acp", "origin": "delegate",
         "picker_hidden": True},
        # System worktree -> hidden.
        {"id": "anomalous-potato-win-syst", "title": "daemon", "status": "active",
         "started_at": "2026-06-27T17:00:00", "turn_count": 0, "state": "wip",
         "kind": "system", "interface": "cli", "origin": "system",
         "picker_hidden": True},
    ]
    recs = {w["id"][-4:]: derive.norm(w, *local) for w in raws}
    # Visibility keys on origin (picker_hidden), not kind.
    assert recs["nfnf"]["hidden"] is False
    assert recs["dldl"]["hidden"] is True
    assert recs["syst"]["hidden"] is True
    # Labels name the type from the marks.
    assert recs["nfnf"]["title"].startswith("[acp] ")
    assert recs["dldl"]["title"].startswith("[delegate] ")
    assert recs["syst"]["title"].startswith("[system] ")

    src = types.SimpleNamespace()
    src.LOCAL = local
    src.is_local = lambda m, e: (m, e) == src.LOCAL
    src.LOCAL_LABEL = "anomalous-potato · win"
    src.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
    src.bucket = derive.bucket
    src.for_machine = derive.for_machine
    src.load = lambda: [derive.norm(w, *local) for w in raws]

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)):
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            # Default: the NF (user-origin) bridge worktree is visible; the
            # delegate + system ones are hidden behind Toggle-hidden.
            ids = {r["id4"] for r in _fixture_list_records(scr)}
            assert "nfnf" in ids
            assert "dldl" not in ids and "syst" not in ids
            assert cast(Callable[[], int], scr._hidden_count)() == 2          # delegate + system
            scr.show_hidden = True
            ids = {r["id4"] for r in _fixture_list_records(scr)}
            assert "dldl" in ids and "syst" in ids

    asyncio.run(run())


def test_banner_version_tracks_build_info(monkeypatch: pytest.MonkeyPatch) -> None:
    """The picker banner version is derived from the real package version
    (``_build_info`` -> package metadata), never a hand-maintained literal.

    Regression for the banner that silently froze at ``1.5.3-dev69`` while the
    package shipped dev97: a stale constant must not be able to reappear.
    """
    from worktree_manager.production_picker import _build_info
    from worktree_manager.production_picker.picker_tui import engine

    monkeypatch.setitem(_build_info.BUILD_INFO, "version", "9.9.9-devTEST")
    assert engine._resolve_version() == "9.9.9-devTEST"


def test_banner_version_falls_back_when_build_info_blank(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no build-info version, fall back to installed metadata / ``dev`` --
    never the old frozen ``1.5.3-dev69`` literal."""
    from worktree_manager.production_picker import _build_info
    from worktree_manager.production_picker.picker_tui import engine

    monkeypatch.setattr(_build_info, "BUILD_INFO", {}, raising=False)
    v = engine._resolve_version()
    assert v and v != "1.5.3-dev69"


def test_run_detaches_console_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    """``data_ssh._run`` must give its child an empty stdin, never the console.

    Regression for the picker freezing keyboard input until the SSH load
    fan-out exits: an ``ssh`` child that inherits the terminal stdin reads the
    operator's keystrokes out from under Textual's input reader (which reads
    the same console handle), so keys never reach the app until ssh dies.
    """
    import subprocess

    from worktree_manager.production_picker.picker_tui import data_ssh

    seen: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    run_ssh = cast(Callable[[list[str], int], subprocess.CompletedProcess[str]], data_ssh._run)
    run_ssh(["ssh", "host", "agent-worktrees list"], 5)
    assert seen.get("stdin") is subprocess.DEVNULL


def test_live_loader_spawn_detaches_console_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    """The killable prefetch runner (``LiveLoader._spawn``) must also detach
    stdin so a backgrounded ssh load can't swallow keyboard input."""
    import subprocess

    from worktree_manager.production_picker.picker_tui import data_ssh

    seen: dict[str, object] = {}

    class _FakeProc:
        returncode = 0

        def __init__(self, argv: list[str], **kwargs: object) -> None:
            seen.update(kwargs)

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            return ("{}", "")

        def poll(self) -> int:
            return 0

    monkeypatch.setattr(subprocess, "Popen", _FakeProc)
    loader = cast(Callable[[list[data_ssh.Source]], data_ssh.LiveLoader], data_ssh.LiveLoader)([])
    run_ssh = cast(Callable[[list[str], int], subprocess.CompletedProcess[str]], loader._spawn)
    run_ssh(["ssh", "host", "agent-worktrees list"], 5)
    assert seen.get("stdin") is subprocess.DEVNULL


def test_maintenance_ssh_detaches_console_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remote Maintenance ops run while the TUI is up, so their ssh child must
    detach stdin too (same input-theft class as the load fan-out)."""
    import subprocess

    from worktree_manager.production_picker.picker_tui import maintenance

    seen: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    maintenance._ssh_json(["ssh", "host", "agent-worktrees sync"], timeout=5)
    assert seen.get("stdin") is subprocess.DEVNULL


def test_profiles_pivot_survives_empty_host_cols() -> None:
    """Arrowing through the Profiles pivot with **no** configured host columns
    must not crash (issue #149).

    ``_fixture_source`` exposes no ``host_cols`` hook, so the engine falls back
    to the empty ``_DEFAULT_HOST_COLS`` -- the exact state a machines.yaml with
    no native-terminal copilot host produces. Previously this raised
    ``IndexError`` in ``_visible_pcols`` (grid render), ``IndexError`` in the
    PR-zone footer hint, and ``ZeroDivisionError`` on Left/Right (``% len(
    host_cols)``)."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            assert scr.host_cols == []          # precondition: no host columns
            scr.htab = 2                          # Profiles pivot
            scr.sel = cast(Callable[[], tuple[str, int]], scr.default_sel)()           # lands in the PR zone
            await pilot.pause()                   # render body + footer (no crash)
            for k in ("right", "left", "space", "down", "up", "right"):
                await pilot.press(k)
                await pilot.pause()
            # Reaching here without an exception is the assertion.

    asyncio.run(run())


def test_run_spawns_ssh_off_console_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """``data_ssh._run`` must keep the ssh child off our console on Windows so a
    failing ssh can't clear the console VT-input mode and break arrows (#148)."""
    import subprocess

    from worktree_manager.production_picker.picker_tui import data_ssh

    seen: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(
        data_ssh, "os", types.SimpleNamespace(**{**vars(getattr(data_ssh, "os")), "name": "nt"})
    )
    monkeypatch.setattr(data_ssh, "_CREATE_NO_WINDOW", 0x08000000)
    monkeypatch.setattr(subprocess, "run", fake_run)
    run_ssh = cast(Callable[[list[str], int], subprocess.CompletedProcess[str]], data_ssh._run)
    run_ssh(["ssh", "host", "agent-worktrees list"], 5)
    assert cast(int, seen.get("creationflags", 0)) & 0x08000000
    assert seen.get("stdin") is subprocess.DEVNULL


def test_run_no_creationflags_on_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    """On POSIX ``_run`` passes no Windows creationflags (would error)."""
    import subprocess

    from worktree_manager.production_picker.picker_tui import data_ssh

    seen: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(
        data_ssh,
        "os",
        types.SimpleNamespace(**{**vars(getattr(data_ssh, "os")), "name": "posix"}),
    )
    monkeypatch.setattr(subprocess, "run", fake_run)
    run_ssh = cast(Callable[[list[str], int], subprocess.CompletedProcess[str]], data_ssh._run)
    run_ssh(["ssh", "host", "agent-worktrees list"], 5)
    assert "creationflags" not in seen


def test_spawn_spawns_ssh_off_console_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """``LiveLoader._spawn`` must add CREATE_NO_WINDOW on Windows (#148),
    alongside the existing CREATE_NEW_PROCESS_GROUP."""
    import subprocess

    from worktree_manager.production_picker.picker_tui import data_ssh

    seen: dict[str, object] = {}

    class _FakeProc:
        returncode = 0

        def __init__(self, argv: list[str], **kwargs: object) -> None:
            seen.update(kwargs)

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            return ("{}", "")

        def poll(self) -> int:
            return 0

    monkeypatch.setattr(
        data_ssh, "os", types.SimpleNamespace(**{**vars(getattr(data_ssh, "os")), "name": "nt"})
    )
    monkeypatch.setattr(data_ssh, "_CREATE_NO_WINDOW", 0x08000000)
    monkeypatch.setattr(subprocess, "Popen", _FakeProc)
    loader = cast(Callable[[list[data_ssh.Source]], data_ssh.LiveLoader], data_ssh.LiveLoader)([])
    run_ssh = cast(Callable[[list[str], int], subprocess.CompletedProcess[str]], loader._spawn)
    run_ssh(["ssh", "host", "agent-worktrees list"], 5)
    assert cast(int, seen.get("creationflags", 0)) & 0x08000000
    assert seen.get("stdin") is subprocess.DEVNULL


def test_maintenance_ssh_off_console_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remote Maintenance ssh ops must also run off our console on Windows."""
    import subprocess

    from worktree_manager.production_picker.picker_tui import maintenance

    seen: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(
        maintenance,
        "os",
        types.SimpleNamespace(**{**vars(getattr(maintenance, "os")), "name": "nt"}),
    )
    monkeypatch.setattr(maintenance, "no_window_flags", lambda: 0x08000000)
    monkeypatch.setattr(subprocess, "run", fake_run)
    maintenance._ssh_json(["ssh", "host", "agent-worktrees sync"], timeout=5)
    assert cast(int, seen.get("creationflags", 0)) & 0x08000000
    assert seen.get("stdin") is subprocess.DEVNULL


# --- Registered (cross-plugin) pivot: TASKS ---------------------------------

def _write_tasks_manifest(directory: Path) -> None:
    import json
    manifest = {
        "label": "Tasks",
        "after": "Worktrees",
        "list": [sys.executable, "--machine", "{machine}"],
        "entry": {
            "id": "id", "title": "title", "worktree": "target_worktree",
            "subtitle": "repo_name", "badges": ["labels"],
        },
        "empty_hint": "No proposed tasks.",
        "actions": [
            {"key": "open", "label": "Open into a CLI session",
             "run": [sys.executable, "{id}"]},
            {"key": "abandon", "label": "Abandon",
             "run": [sys.executable, "{task_id}"],
             "confirm": True},
        ],
    }
    (directory / "agent-dispatch.json").write_text(json.dumps(manifest), encoding="utf-8")


def _write_tasks_manifest_with_create(directory: Path, *, confirm: bool = False) -> None:
    """A Tasks manifest with a pivot-level ``create_action`` (Phase B,
    picker-new-session-prompt-and-composer) -- one text field (``title``) and
    one textarea field (``prompt``), mirroring the Tasks-pane effort's own
    planned field shape closely enough to exercise the generic mechanism."""
    import json
    manifest = {
        "label": "Tasks",
        "after": "Worktrees",
        "list": [sys.executable],
        "entry": {"id": "id", "title": "title"},
        "empty_hint": "No proposed tasks.",
        "create_action": {
            "label": "New task",
            "fields": [
                {"name": "title", "type": "text"},
                {"name": "prompt", "type": "textarea"},
            ],
            "run": [sys.executable, "create", "{field.title}",
                    "--prompt", "{field.prompt}"],
            "confirm": confirm,
        },
    }
    (directory / "agent-dispatch.json").write_text(json.dumps(manifest), encoding="utf-8")


def _write_tasks_manifest_with_dynamic_create(directory: Path, *, options_py_expr: str) -> None:
    """A Tasks manifest whose ``create_action`` has a ``criteria`` field
    sourced from a live ``options_command`` (Phase B item 3): a short Python
    one-liner standing in for ``agent-dispatch registrar vocabulary --json``,
    so the test exercises the real subprocess-resolution + JSON-parsing path
    without depending on agent-dispatch being installed."""
    import json
    manifest = {
        "label": "Tasks",
        "after": "Worktrees",
        "list": [sys.executable],
        "entry": {"id": "id", "title": "title"},
        "empty_hint": "No proposed tasks.",
        "create_action": {
            "label": "New task",
            "fields": [
                {"name": "title", "type": "text"},
                {"name": "criteria", "type": "multichoice",
                 "options_command": [sys.executable, "-c", options_py_expr]},
            ],
            "run": [sys.executable, "create", "{field.title}",
                    "--criteria-json", "{field.criteria}"],
        },
    }
    (directory / "agent-dispatch.json").write_text(json.dumps(manifest), encoding="utf-8")


class _FakeRuntime:
    from collections.abc import Mapping, Sequence

    from worktree_manager.production_picker.picker_tui.pivot_manifest import PivotAction

    def __init__(self, rows: list[_Record]) -> None:
        self.rows = rows
        self.actions: list[tuple[str, dict[str, object]]] = []
        self.invalidated = False

    def ensure(self, machine: str) -> None:
        pass

    def get(self, machine: str) -> tuple[str, list[_Record], str]:
        return ("ready", self.rows, "")

    def invalidate(self, machine: str | None = None) -> None:
        self.invalidated = True

    def run_action(self, action: PivotAction, ctx: Mapping[str, object]) -> tuple[bool, str]:
        self.actions.append((action.key, dict(ctx)))
        return (True, "done")

    def run_resolved(
        self, argv: Sequence[str], *, preserve_output: bool = False,
        scopes: Sequence[str] | None = (),
    ) -> tuple[bool, str]:
        # A5 form path: record the already-substituted argv the engine builds.
        self.resolved = list(argv)
        return (True, "done")


def _seed_fake_tasks(scr: PickerScreen, rows: list[_Record]) -> _FakeRuntime:
    reg = scr.registered_pivots[0]
    rt = _FakeRuntime(rows)
    scr._pivot_runtimes[reg.name] = rt
    return rt


def test_registered_pivot_inserted_between_worktrees_and_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod

    d = tmp_path / "pivots"
    d.mkdir()
    _write_tasks_manifest(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()
            assert scr.htabs == [
                "Worktrees", "Tasks", "Maintenance", "Profiles", "Installation & Updates",
                "Authentication",
            ]
            kind = cast(Callable[[int], str], scr._kind)
            assert kind(1) == "registered"
            assert kind(2) == "maintenance"  # built-ins shifted, not renumbered logic
            assert kind(3) == "profiles"

    asyncio.run(run())


def test_registered_pivot_lists_and_navigates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod

    d = tmp_path / "pivots"
    d.mkdir()
    _write_tasks_manifest(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows: list[_Record] = [
        {"id": "t1", "title": "First task", "target_worktree": "wt-a",
         "repo_name": "repoA", "labels": ["handoff"]},
        {"id": "t2", "title": "Second task", "target_worktree": None,
         "repo_name": "repoB", "labels": []},
    ]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            _seed_fake_tasks(scr, rows)
            scr.htab = scr.htabs.index("Tasks")
            scr.sel = cast(Callable[[], tuple[str, int]], scr.default_sel)()
            scr.refresh()
            await pilot.pause()

            actual = cast(Callable[[], list[_Record]], scr._task_rows)()
            assert [
                {key: value for key, value in row.items() if not key.startswith("_manager_")}
                for row in actual
            ] == rows
            assert all(row["_manager_scope_state"] == "ready" for row in actual)
            # One ('T', i) stop per task; machine sub-nav ('M') present.
            stops = cast(Callable[[], list[tuple[str, int]]], scr.stops)
            zones = [z for z, _ in stops()]
            assert zones.count("T") == 2
            assert ("M", 0) in stops()
            # Grouped by worktree.
            task_groups = cast(
                Callable[[], list[tuple[str, list[tuple[int, _Record]]]]], scr._task_groups,
            )
            groups = dict((g, [i for i, _ in items]) for g, items in task_groups())
            assert "wt-a" in groups
            # Body renders the task titles.
            plain = pcap.screen_to_text(scr)
            assert "First task" in plain
            assert "Second task" in plain

    asyncio.run(run())


def test_registered_pivot_groups_by_status_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the manifest declares ``entry.group`` (the agent-dispatch board's
    status group), the Tasks pivot groups by that field instead of the worktree
    field, and renders the group sections in the provider's first-seen order --
    so ``inbox --board``'s priority ordering (Blocked -> Proposed -> Queued ->
    Started -> Completed -> Abandoned) becomes the section order, and a steered
    task moves from Blocked to Started rather than vanishing."""
    import json as _json

    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod

    d = tmp_path / "pivots"
    d.mkdir()
    manifest = {
        "label": "Tasks", "after": "Worktrees", "list": [sys.executable],
        "entry": {
            "id": "id", "title": "title", "worktree": "target_worktree",
            "subtitle": "repo_name", "group": "group", "badges": ["labels"],
        },
        "empty_hint": "No tasks.",
        "actions": [
            {"key": "open", "label": "Open", "run": [sys.executable, "{id}"]}
        ],
    }
    (d / "agent-dispatch.json").write_text(_json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    # Rows arrive already ordered by group priority (as --board emits them), each
    # tagged with its status group; two share a group to prove membership.
    rows: list[_Record] = [
        {"id": "b1", "title": "blocked one", "group": "Blocked", "target_worktree": "wt-x"},
        {"id": "p1", "title": "proposed one", "group": "Proposed", "target_worktree": None},
        {"id": "s1", "title": "started one", "group": "Started", "target_worktree": "wt-x"},
        {"id": "s2", "title": "started two", "group": "Started", "target_worktree": "wt-y"},
    ]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            _seed_fake_tasks(scr, rows)
            scr.htab = scr.htabs.index("Tasks")
            scr.sel = cast(Callable[[], tuple[str, int]], scr.default_sel)()
            scr.refresh()
            await pilot.pause()

            task_groups = cast(
                Callable[[], list[tuple[str, list[tuple[int, _Record]]]]], scr._task_groups,
            )
            groups = task_groups()
            # Grouped by status, NOT worktree, in first-seen (priority) order.
            assert [g for g, _ in groups] == ["Blocked", "Proposed", "Started"]
            members = {g: [r["id"] for _, r in items] for g, items in groups}
            assert members["Blocked"] == ["b1"]
            assert members["Proposed"] == ["p1"]
            assert members["Started"] == ["s1", "s2"]

    asyncio.run(run())


def test_tasks_view_component_renders_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F5 slice 6: the registered-pivot (Tasks) body is rendered by an
    encapsulated ``TasksView`` component, not inlined in ``build_body``. Assert
    (a) the engine exposes a ``tasks_view`` component and the old inline row
    helpers are gone from the engine; (b) build_body routes the Tasks body
    through the component, which emits the ``("T", i)`` task stops with grouped
    sections pinned and renders the task titles. The read-only task data +
    pivot context stay on the engine (the pivot is background-loaded, no editable
    state to move)."""
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod
    from worktree_manager.production_picker.picker_tui.engine import TasksView

    d = tmp_path / "pivots"
    d.mkdir()
    _write_tasks_manifest(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows: list[_Record] = [
        {"id": "t1", "title": "First task", "target_worktree": "wt-a",
         "repo_name": "repoA", "labels": ["handoff"]},
        {"id": "t2", "title": "Second task", "target_worktree": None,
         "repo_name": "repoB", "labels": []},
    ]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            _seed_fake_tasks(scr, rows)
            scr.htab = scr.htabs.index("Tasks")
            scr.sel = cast(Callable[[], tuple[str, int]], scr.default_sel)()
            scr.refresh()
            await pilot.pause()

            # (a) The component exists; the inline row-render helpers moved off
            # the engine onto it. The read-only task data helpers + pivot context
            # stay on the engine (reached from the component via self._eng).
            assert isinstance(scr.tasks_view, TasksView)
            assert not hasattr(scr, "_task_status_row")
            assert not hasattr(scr, "_task_row")
            assert hasattr(scr.tasks_view, "build")
            assert hasattr(scr.tasks_view, "_status_row")

            # (b) build_body routes the Tasks body through the component, which
            # emits one ("T", i) stop per task with grouped sections pinned.
            vrows = scr.build_body(118)
            stops = [getattr(v, "stop", None) for v in vrows]
            assert stops.count(("T", 0)) == 1
            assert any(s == ("T", 1) for s in stops)
            assert any(
                (stop := getattr(v, "stop", None)) and stop[0] == "T"
                and getattr(v, "pin_section", None) is not None
                for v in vrows)
            # Body renders the task titles (through the composed display).
            plain = pcap.screen_to_text(scr)
            assert "First task" in plain
            assert "Second task" in plain

    asyncio.run(run())


def _write_codespaces_manifest(directory: Path) -> None:
    """A columns+summary (D1) pivot manifest, modelling the CodeSpaces tab."""
    import json
    manifest = {
        "label": "CodeSpaces",
        "after": "Worktrees",
        "list": [sys.executable],
        "columns": [
            {"key": "name", "header": "codespace", "width": 24},
            {"key": "disposition", "header": "state", "width": 10, "style": "yellow"},
            {"key": "cores", "header": "cores", "width": 5, "align": "r"},
        ],
        "summary": "{spent_cores}/{total_cores} cores \u00b7 {headroom_cores} free",
    }
    (directory / "agent-codespaces.json").write_text(json.dumps(manifest), encoding="utf-8")


class _FakeRuntimeSummary(_FakeRuntime):
    """A fake runtime that also serves a D1 summary dict (get_summary)."""

    def __init__(self, rows: list[_Record], summary: dict[str, object]) -> None:
        super().__init__(rows)
        self.summary = summary

    def get_summary(self, machine: str) -> dict[str, object]:
        return dict(self.summary)


def test_registered_pivot_columns_and_summary_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D1: a pivot declaring ``columns`` renders a table (column header + one row
    per entry across the declared columns) and its ``summary`` template renders a
    header line filled from the provider's summary dict."""
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod

    d = tmp_path / "pivots"
    d.mkdir()
    _write_codespaces_manifest(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows = [
        {"name": "feature-a-7qv4", "disposition": "in-use", "cores": 32},
        {"name": "feature-b-x65q", "disposition": "idle", "cores": 32},
    ]
    summary: dict[str, object] = {"spent_cores": 32, "total_cores": 64, "headroom_cores": 32}
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            reg = scr.registered_pivots[0]
            rt = _FakeRuntimeSummary(rows, summary)
            scr._pivot_runtimes[reg.name] = rt
            scr.htab = scr.htabs.index("CodeSpaces")
            scr.sel = cast(Callable[[], tuple[str, int]], scr.default_sel)()
            scr.refresh()
            await pilot.pause()

            # One ("T", i) stop per codespace entry (flat, not grouped).
            vrows = scr.build_body(118)
            stops = [getattr(v, "stop", None) for v in vrows]
            assert stops.count(("T", 0)) == 1
            assert any(s == ("T", 1) for s in stops)

            plain = pcap.screen_to_text(scr)
            # Column header (upper-cased) + cell values render.
            assert "CODESPACE" in plain
            assert "feature-a-7qv4" in plain
            assert "in-use" in plain
            # Summary line rendered from the template + summary dict.
            assert "32/64 cores" in plain
            assert "32 free" in plain

    asyncio.run(run())


def test_registered_pivot_banner_renders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#980: a provider that puts ``banner_text`` in its summary payload gets a
    prominent alert line rendered above the list -- shown even when the entry
    list is EMPTY (the missing-``codespace``-scope case, where the pivot would
    otherwise look like an opaque empty tab)."""
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod

    d = tmp_path / "pivots"
    d.mkdir()
    _write_codespaces_manifest(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    banner = "gh token is missing the 'codespace' scope -- run: gh auth refresh"
    summary = {
        "spent_cores": 0, "total_cores": 64, "headroom_cores": 64,
        "banner_text": banner, "banner_level": "warn",
    }

    async def run() -> None:
        app = PickerApp(_fixture_source(), live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            reg = scr.registered_pivots[0]
            # No entries: the scope-gap case (gh returns an empty roster).
            scr._pivot_runtimes[reg.name] = _FakeRuntimeSummary([], summary)
            scr.htab = scr.htabs.index("CodeSpaces")
            scr.sel = cast(Callable[[], tuple[str, int]], scr.default_sel)()
            scr.refresh()
            await pilot.pause()

            plain = pcap.screen_to_text(scr)
            # The banner (with its actionable remedy) is unmissable despite the
            # empty list.
            assert "codespace' scope" in plain
            assert "gh auth refresh" in plain

    asyncio.run(run())


def test_banner_line_helper_levels() -> None:
    """``_banner_line`` renders only when the summary carries ``banner_text``,
    and maps ``banner_level`` to an icon (⚠ warn / ✗ error / ℹ info)."""
    # Resolve the render component that owns _banner_line regardless of its
    # exact class name (it lives beside _summary_line).
    from rich.text import Text

    import worktree_manager.production_picker.picker_tui.engine as eng_mod
    holder = None
    for obj in vars(eng_mod).values():
        if isinstance(obj, type) and hasattr(obj, "_banner_line") and hasattr(obj, "_summary_line"):
            holder = obj
            break
    assert holder is not None
    instantiate = cast(Callable[[type[object]], object], holder.__new__)
    inst = instantiate(holder)
    banner_line = cast(Callable[[dict[str, str], int], Text | None], getattr(inst, "_banner_line"))
    assert banner_line({}, 80) is None
    assert banner_line({"banner_text": ""}, 80) is None
    warn = banner_line({"banner_text": "scope missing"}, 80)
    assert warn is not None and "\u26a0" in warn.plain and "scope missing" in warn.plain
    err = banner_line({"banner_text": "boom", "banner_level": "error"}, 80)
    assert err is not None
    assert "\u2717" in err.plain
    info = banner_line({"banner_text": "fyi", "banner_level": "info"}, 80)
    assert info is not None
    assert "\u2139" in info.plain


class _ColumnRenderer(Protocol):
    from rich.text import Text

    from worktree_manager.production_picker.picker_tui.pivots import Column

    def _fitted_columns(self, reg: types.SimpleNamespace, width: int) -> tuple[Column, ...]: ...

    def _column_header(self, cols: tuple[Column, ...], width: int, dropped: int) -> Text: ...

    def _column_row(
        self, cols: tuple[Column, ...], rec: dict[str, str], width: int,
        selected: bool, worktree_field: str,
    ) -> Text: ...


def _column_render_holder() -> _ColumnRenderer:
    """Resolve the render component owning ``_fitted_columns``/``_column_header``
    (see ``test_banner_line_helper_levels`` for the same resolve-by-shape
    pattern -- avoids hardcoding the exact class name)."""
    import worktree_manager.production_picker.picker_tui.engine as eng_mod
    for obj in vars(eng_mod).values():
        if isinstance(obj, type) and hasattr(obj, "_fitted_columns") and hasattr(obj, "_column_header"):
            instantiate = cast(Callable[[type[object]], object], obj.__new__)
            return cast(_ColumnRenderer, instantiate(obj))
    raise AssertionError("no _fitted_columns/_column_header holder found")


def test_fitted_columns_drops_low_priority_when_narrow() -> None:
    """Phase 3 follow-up (#agent-dispatch-tasks-pane-ux-overhaul): narrowing the
    render width below the declared columns' total drops the highest-priority-
    number column(s) first, keeping the flex (``title``) column."""
    from worktree_manager.production_picker.picker_tui.pivots import Column

    inst = _column_render_holder()
    reg = types.SimpleNamespace(columns=(
        Column(key="title", header="TITLE", width=None, priority=1),
        Column(key="id", header="ID", width=8, priority=2),
        Column(key="artifacts", header="ARTIFACTS", width=20, priority=8),
    ))
    wide = inst._fitted_columns(reg, 80)
    assert [c.key for c in wide] == ["title", "id", "artifacts"]

    narrow = inst._fitted_columns(reg, 20)
    keys = [c.key for c in narrow]
    assert "title" in keys
    assert "artifacts" not in keys  # highest priority number drops first
    assert len(narrow) < len(reg.columns)


def test_column_header_renders_dropped_count_indicator() -> None:
    """``_column_header``'s ``dropped`` param renders a compact ``+N`` at the
    end of the header row -- distinguishing a genuinely empty column from one
    the fit algorithm merely dropped at a narrow viewport -- and is silently
    omitted when there isn't spare width (never wraps the header)."""
    from worktree_manager.production_picker.picker_tui.pivots import Column

    inst = _column_render_holder()
    cols = (Column(key="title", header="TITLE", width=10),)

    no_drop = inst._column_header(cols, 40, 0)
    assert "+" not in no_drop.plain

    with_drop = inst._column_header(cols, 40, 2)
    assert "+2" in with_drop.plain
    assert with_drop.cell_len == 40  # still fills the full row width

    # No spare width for the indicator: omitted rather than truncated/wrapped.
    tight = inst._column_header(cols, 11, 2)
    assert "+" not in tight.plain
    assert tight.cell_len == 11


def test_column_row_shows_worktree_short_id_not_a_front_truncated_prefix() -> None:
    """Phase 4 item 1 finding (agent-dispatch-tasks-pane-ux-overhaul): the
    real ``agent-dispatch-board`` emits the claiming worktree's FULL id (e.g.
    ``build-host-1-20260916-140200-a1c4``, ~30+ chars) in ``target_worktree``
    -- the demo preview fixture used already-4-char ids (``a1c4``), which
    happen to fit the WT column's declared width and masked that the generic
    per-cell ``_clip`` truncates from the FRONT, so a real id rendered as a
    meaningless prefix fragment (e.g. ``buil…``) instead of the vision's
    promised "claiming worktree's 4-digit id". ``_enrich_pivot_rows`` must
    fill ``_worktree_short`` (the trailing 4 chars, matching the Worktrees
    list's own ``id4`` convention), and ``_column_row`` must render the
    ``worktree_field`` column from it instead of the raw value."""
    from worktree_manager.production_picker.picker_tui.pivots import Column

    inst = _column_render_holder()
    cols = (Column(key="target_worktree", header="WT", width=5, align="l"),)
    real_id = "build-host-1-20260916-140200-a1c4"
    rec = {"target_worktree": real_id, "_worktree_short": real_id[-4:]}

    cell = inst._column_row(cols, rec, 20, False, "target_worktree")

    assert "a1c4" in cell.plain
    assert "buil" not in cell.plain


def test_column_row_falls_back_to_raw_value_for_a_non_worktree_column() -> None:
    """A column whose key isn't the pivot's ``worktree_field`` (or a pivot with
    none) renders the raw value unchanged -- the short-id substitution is
    scoped to exactly the one column it fixes."""
    from worktree_manager.production_picker.picker_tui.pivots import Column

    inst = _column_render_holder()
    cols = (Column(key="title", header="TITLE", width=10, align="l"),)
    rec = {"title": "Some task title", "_worktree_short": "a1c4"}

    cell = inst._column_row(cols, rec, 20, False, "target_worktree")

    assert "a1c4" not in cell.plain
    assert cell.plain.strip().startswith("Some task")


def test_enrich_pivot_rows_fills_worktree_short_from_the_real_field() -> None:
    """``_enrich_pivot_rows`` must compute ``_worktree_short`` without
    mutating the raw ``worktree_field`` value -- other consumers
    (``_task_action_ctx``'s ``{worktree}`` template substitution, the
    Worktree Status card action, etc.) need the real, full id to operate on
    the actual worktree, not a 4-char fragment."""
    import worktree_manager.production_picker.picker_tui.engine as eng_mod

    holder = None
    for obj in vars(eng_mod).values():
        if isinstance(obj, type) and hasattr(obj, "_enrich_pivot_rows"):
            holder = obj
            break
    assert holder is not None
    instantiate = cast(Callable[[type[object]], object], holder.__new__)
    inst = instantiate(holder)
    setattr(inst, "data", [])
    reg = types.SimpleNamespace(worktree_field="target_worktree")
    real_id = "build-host-1-20260916-140200-a1c4"
    rows: list[dict[str, str | None]] = [
        {"target_worktree": real_id}, {"target_worktree": None},
    ]

    enrich_rows = cast(
        Callable[[types.SimpleNamespace, list[dict[str, str | None]]], None],
        getattr(inst, "_enrich_pivot_rows"),
    )
    enrich_rows(reg, rows)

    assert rows[0]["_worktree_short"] == "a1c4"
    assert rows[0]["target_worktree"] == real_id  # untouched
    assert rows[1]["_worktree_short"] == ""


class _ClaimLookupFixture(Protocol):
    pivots: list[dict[str, object]]
    _pivot_runtimes: dict[str, object]
    _pivot_machine_id: Callable[[], str]
    _machine_key_map: Callable[[], dict[str, str]]

    def _worktree_claiming_task(self, rec: dict[str, str]) -> tuple[_Record, str | None] | None: ...


def _pickerscreen_holder() -> _ClaimLookupFixture:
    """Resolve the ``PickerScreen`` class (shape-resolve, matching
    ``_column_render_holder``'s pattern) so tests don't hardcode a name that
    could shift if the class is renamed/split."""
    import worktree_manager.production_picker.picker_tui.engine as eng_mod
    for obj in vars(eng_mod).values():
        if isinstance(obj, type) and hasattr(obj, "_worktree_claiming_task"):
            instantiate = cast(Callable[[type[object]], object], obj.__new__)
            return cast(_ClaimLookupFixture, instantiate(obj))
    raise AssertionError("no _worktree_claiming_task holder found")


class _FakeClaimRuntime:
    def __init__(self, state: str, rows: list[_Record]) -> None:
        self._state, self._rows = state, rows

    def get(self, _machine: str) -> tuple[str, list[_Record], str]:
        return (self._state, self._rows, "")


def test_worktree_claiming_task_matches_by_full_id() -> None:
    """Phase 4 REVERSE cross-link (agent-dispatch-tasks-pane-ux-overhaul):
    a Worktrees row whose id exactly matches a cached registered-pivot task
    row's ``worktree_field`` value is found, along with the pivot's own
    declared ``group_field`` (real-review finding: not a hardcoded
    ``"group"`` -- a manifest may name its phase field anything)."""
    inst = _pickerscreen_holder()
    reg = types.SimpleNamespace(name="agent-dispatch", worktree_field="target_worktree",
                                 group_field="group")
    task_row = {"id": "t1", "target_worktree": "host-win-20260916-233618-927b",
                "group": "Started"}
    inst.pivots = [{"kind": "registered", "pivot": reg}]
    inst._pivot_runtimes = {"agent-dispatch": _FakeClaimRuntime("ready", [task_row])}
    inst._pivot_machine_id = lambda: "host"

    rec = {"id": "host-win-20260916-233618-927b", "id4": "927b"}
    assert inst._worktree_claiming_task(rec) == (task_row, "group")


def test_worktree_claiming_task_matches_a_short_fixture_style_id4() -> None:
    """A cached task row whose ``worktree_field`` is already a short,
    4-char id (the demo preview fixture's style, e.g. ``a1c4``) matches a
    Worktrees row by its ``id4`` -- distinct from a real board's full id,
    which is matched by exact equality instead (see the sibling test
    above)."""
    inst = _pickerscreen_holder()
    reg = types.SimpleNamespace(name="agent-dispatch", worktree_field="target_worktree",
                                 group_field="group")
    task_row = {"id": "t1", "target_worktree": "927b", "group": "Blocked"}
    inst.pivots = [{"kind": "registered", "pivot": reg}]
    inst._pivot_runtimes = {"agent-dispatch": _FakeClaimRuntime("ready", [task_row])}
    inst._pivot_machine_id = lambda: "host"

    rec = {"id": "host-win-20260916-233618-927b", "id4": "927b"}
    assert inst._worktree_claiming_task(rec) == (task_row, "group")


def test_worktree_claiming_task_never_conflates_a_trailing_id4_collision() -> None:
    """Real-review finding: two distinct full worktree ids that merely
    SHARE the same trailing 4 hex chars must never be conflated -- a task
    claiming ``other-host-20260101-000000-927b`` is not the task claiming
    THIS worktree (``host-win-20260916-233618-927b``) just because both
    end in ``927b``. Matching must be exact-equality only (full id, or a
    short id4-style value), never a suffix/``endswith`` comparison."""
    inst = _pickerscreen_holder()
    reg = types.SimpleNamespace(name="agent-dispatch", worktree_field="target_worktree",
                                 group_field="group")
    collision_task = {"id": "t3", "target_worktree": "other-host-20260101-000000-927b",
                       "group": "Started"}
    inst.pivots = [{"kind": "registered", "pivot": reg}]
    inst._pivot_runtimes = {"agent-dispatch": _FakeClaimRuntime("ready", [collision_task])}
    inst._pivot_machine_id = lambda: "host"

    rec = {"id": "host-win-20260916-233618-927b", "id4": "927b"}
    assert inst._worktree_claiming_task(rec) is None


def test_worktree_claiming_task_returns_none_when_unclaimed_or_not_ready() -> None:
    """No match (a different worktree's task, or the pivot not yet loaded)
    returns ``None`` rather than a false positive or an exception."""
    inst = _pickerscreen_holder()
    reg = types.SimpleNamespace(name="agent-dispatch", worktree_field="target_worktree",
                                 group_field="group")
    other_task = {"id": "t2", "target_worktree": "other-host-20260101-000000-aaaa",
                  "group": "Queued"}
    inst.pivots = [{"kind": "registered", "pivot": reg}]
    inst._pivot_machine_id = lambda: "host"

    inst._pivot_runtimes = {"agent-dispatch": _FakeClaimRuntime("ready", [other_task])}
    rec = {"id": "host-win-20260916-233618-927b", "id4": "927b"}
    assert inst._worktree_claiming_task(rec) is None

    inst._pivot_runtimes = {"agent-dispatch": _FakeClaimRuntime("loading", [])}
    assert inst._worktree_claiming_task(rec) is None


def test_worktree_claiming_task_uses_the_rows_own_machine_not_the_selected_tab() -> None:
    """Real-review finding: browsing the cross-machine "All" scope shows
    worktree rows from every machine, but the currently-selected pivot tab
    (``_pivot_machine_id``) names only ONE of them -- always querying that
    one would silently omit the badge for every OTHER machine's worktrees.
    Resolve the scope from the worktree row's own ``machine`` display name
    (translated through ``_machine_key_map``, same as ``_pivot_machine_id``
    does for the selected tab) instead."""

    class _ScopeAwareRuntime:
        def __init__(self, rows_by_scope: dict[str, list[_Record]]) -> None:
            self._rows_by_scope = rows_by_scope

        def get(self, scope: str) -> tuple[str, list[_Record], str]:
            rows = self._rows_by_scope.get(scope)
            return ("ready", rows, "") if rows is not None else ("idle", [], "")

    inst = _pickerscreen_holder()
    reg = types.SimpleNamespace(name="agent-dispatch", worktree_field="target_worktree",
                                 group_field="group", list_cmd=("tasks", "{machine}"))
    remote_task = {"id": "t4", "target_worktree": "remote-win-20260101-000000-abcd",
                    "group": "Started"}
    inst.pivots = [{"kind": "registered", "pivot": reg}]
    inst._pivot_runtimes = {"agent-dispatch": _ScopeAwareRuntime({"remote-key": [remote_task]})}
    inst._machine_key_map = lambda: {"Remote-Display": "remote-key"}
    # The selected tab is "All" (or some unrelated machine) -- irrelevant here.
    inst._pivot_machine_id = lambda: "local-key"

    rec = {"id": "remote-win-20260101-000000-abcd", "id4": "abcd", "machine": "Remote-Display"}
    assert inst._worktree_claiming_task(rec) == (remote_task, "group")


def test_worktree_claiming_task_uses_account_scope_for_account_scoped_pivots() -> None:
    """Real-review finding: an ``account_scoped`` registration's runtime
    caches its rows under the empty scope key (matching
    ``PickerScreen._pivot_scope_key``'s own convention), never per-machine
    -- looking it up with the machine id instead would always miss, so a
    matching task would silently never show its badge."""

    class _ScopeAwareRuntime:
        def __init__(self, rows_by_scope: dict[str, list[_Record]]) -> None:
            self._rows_by_scope = rows_by_scope

        def get(self, scope: str) -> tuple[str, list[_Record], str]:
            rows = self._rows_by_scope.get(scope)
            return ("ready", rows, "") if rows is not None else ("idle", [], "")

    inst = _pickerscreen_holder()
    reg = types.SimpleNamespace(name="agent-codespaces", worktree_field="target_worktree",
                                 account_scoped=True, group_field="group")
    task_row = {"id": "cs1", "target_worktree": "host-win-20260916-233618-927b",
                "group": "Started"}
    inst.pivots = [{"kind": "registered", "pivot": reg}]
    inst._pivot_runtimes = {"agent-codespaces": _ScopeAwareRuntime({"": [task_row]})}
    inst._pivot_machine_id = lambda: "host"

    rec = {"id": "host-win-20260916-233618-927b", "id4": "927b"}
    assert inst._worktree_claiming_task(rec) == (task_row, "group")


@pytest.mark.parametrize("width", [48, 118, 600])
def test_full_canonical_title_is_only_shortened_at_the_actual_picker_consumer(width: int) -> None:
    from rich.text import Text
    from textual.widgets.option_list import Option

    from worktree_manager.production_picker.picker_tui.engine_render_types import (
        WorktreesView as WorktreesRenderer,
    )
    from worktree_manager.production_picker.picker_tui.engine_views import WorktreesView

    title = "Full identifying title " * 21 + "complete"
    record = derive.norm(
        {"id": "fixture-full-title", "title": title, "state": "wip"}, "fixture", "Win",
    )
    view = WorktreesView(types.SimpleNamespace(_worktree_claiming_task=lambda _record: None))
    line = cast(WorktreesRenderer, view)._detail_line(record, width)
    option = Option(line)
    prompt = cast(Text, option.prompt)
    assert prompt.cell_len <= width
    assert record["title"] == title
    if width < len(title) + 6:
        assert prompt.plain.rstrip().endswith("\u2026")
        assert title not in prompt.plain
    else:
        assert title in prompt.plain


def test_detail_line_shows_task_phase_badge_for_a_claimed_worktree() -> None:
    """The Worktrees-list detail line renders a `` · <Phase>`` badge, in the
    same task_phase palette the Tasks pivot's own PHASE column uses, when a
    registered pivot's task claims this worktree row -- reading the phase
    from the pivot's OWN declared ``group_field``, not a hardcoded key."""
    import worktree_manager.production_picker.picker_tui.engine as eng_mod
    from worktree_manager.production_picker.picker_tui.engine_render_types import (
        WorktreesView as WorktreesRenderer,
    )

    class _Eng:
        def _worktree_claiming_task(self, _rec: _Record) -> tuple[_Record, str | None] | None:
            return ({"custom_phase_key": "Started"}, "custom_phase_key")

    view = cast(WorktreesRenderer, eng_mod.WorktreesView(_Eng()))
    rec = {"title": "Fix the thing", "state": "wip"}
    line = view._detail_line(rec, 80)

    assert "Started" in line.plain


def test_detail_line_omits_badge_when_the_pivot_declares_no_group_field() -> None:
    """A matched task from a pivot with no declared ``group_field`` shows no
    badge -- there is no real phase value to read, and the raw
    ``worktree_field`` value would be meaningless here (it's just this same
    worktree's own id again)."""
    import worktree_manager.production_picker.picker_tui.engine as eng_mod
    from worktree_manager.production_picker.picker_tui.engine_render_types import (
        WorktreesView as WorktreesRenderer,
    )

    class _Eng:
        def _worktree_claiming_task(self, _rec: _Record) -> tuple[_Record, str | None] | None:
            return ({"target_worktree": "host-win-...-927b"}, None)

    view = cast(WorktreesRenderer, eng_mod.WorktreesView(_Eng()))
    rec = {"title": "Fix the thing", "state": "wip"}
    line = view._detail_line(rec, 80)

    assert "·" not in line.plain


def test_detail_line_omits_badge_for_an_unclaimed_worktree() -> None:
    """No claiming task -> the detail line renders exactly as before (no
    stray `` · `` separator, no layout change)."""
    import worktree_manager.production_picker.picker_tui.engine as eng_mod
    from worktree_manager.production_picker.picker_tui.engine_render_types import (
        WorktreesView as WorktreesRenderer,
    )

    class _Eng:
        def _worktree_claiming_task(self, _rec: _Record) -> tuple[_Record, str | None] | None:
            return None

    view = cast(WorktreesRenderer, eng_mod.WorktreesView(_Eng()))
    rec = {"title": "Fix the thing", "state": "wip"}
    line = view._detail_line(rec, 80)

    assert "·" not in line.plain


def test_detail_line_never_falls_back_to_bare_state() -> None:
    """#3307 follow-up: a row with no live-pulse intent and no disposition
    activity shows no second-line suffix at all -- STATE is its own column
    and must never be duplicated here as a fake "activity"."""
    import worktree_manager.production_picker.picker_tui.engine as eng_mod
    from worktree_manager.production_picker.picker_tui.engine_render_types import (
        WorktreesView as WorktreesRenderer,
    )

    class _Eng:
        def _worktree_claiming_task(self, _rec: _Record) -> tuple[_Record, str | None] | None:
            return None

    view = cast(WorktreesRenderer, eng_mod.WorktreesView(_Eng()))
    rec = {"title": "Fix the thing", "state": "wip"}
    line = view._detail_line(rec, 80)

    assert line.plain.strip() == "Fix the thing"


def test_detail_line_shows_session_head_mismatch_warning() -> None:
    """#3307 Phase 7 (dotfiles#1298): a worktree flagged
    ``session_head_mismatch`` (the asserted head disagrees with the session
    most-recently touched on disk) shows a visible "head mismatch" warning
    on the detail line -- an unflagged row shows nothing extra."""
    import worktree_manager.production_picker.picker_tui.engine as eng_mod
    from worktree_manager.production_picker.picker_tui.engine_render_types import (
        WorktreesView as WorktreesRenderer,
    )

    class _Eng:
        def _worktree_claiming_task(self, _rec: _Record) -> tuple[_Record, str | None] | None:
            return None

    view = cast(WorktreesRenderer, eng_mod.WorktreesView(_Eng()))
    flagged = {"title": "Fix the thing", "state": "wip",
               "session_head_mismatch": True}
    line = view._detail_line(flagged, 80)
    assert "head mismatch" in line.plain
    assert "\u26a0" in line.plain

    unflagged = {"title": "Fix the thing", "state": "wip",
                 "session_head_mismatch": False}
    assert "head mismatch" not in view._detail_line(unflagged, 80).plain


def test_detail_line_prefers_live_intent_then_activity() -> None:
    """Fallback order: live-pulse intent (fresh session) beats the
    disposition-asserted ``activity`` field, which is shown when no live
    pulse is present."""
    import worktree_manager.production_picker.picker_tui.engine as eng_mod
    from worktree_manager.production_picker.picker_tui.engine_render_types import (
        WorktreesView as WorktreesRenderer,
    )

    class _Eng:
        def _worktree_claiming_task(self, _rec: _Record) -> tuple[_Record, str | None] | None:
            return None

    view = cast(WorktreesRenderer, eng_mod.WorktreesView(_Eng()))
    with_both = {"title": "Fix the thing", "state": "wip",
                 "live_pulse": "fresh", "live_intent": "running tests",
                 "activity": "should not show"}
    assert "running tests" in view._detail_line(with_both, 80).plain
    assert "should not show" not in view._detail_line(with_both, 80).plain

    activity_only = {"title": "Fix the thing", "state": "wip",
                      "activity": "running the retry-budget tests"}
    assert "running the retry-budget tests" in view._detail_line(activity_only, 80).plain


def test_row_and_detail_line_alt_shading_skips_focused_or_selected() -> None:
    """#3307 follow-up: the alternating-row background applies to a plain
    row, but never overrides the focus/selection highlight (which already
    carries its own background)."""
    from rich.text import Text

    import worktree_manager.production_picker.picker_tui.engine as eng_mod
    from worktree_manager.production_picker.picker_tui.engine_render_types import (
        WorktreesView as WorktreesRenderer,
    )
    from worktree_manager.production_picker.picker_tui.styles import C_ALT_BG

    class _Eng:
        pulse = 0
        wt_sel: set[str]

        def _checkbox(self, _is_sel: bool) -> None:
            return None

        def _row_key(self, rec: dict[str, str]) -> str:
            return rec["id"]

        def _worktree_claiming_task(self, _rec: _Record) -> tuple[_Record, str | None] | None:
            return None

    eng = _Eng()
    eng.wt_sel = set()
    view = eng_mod.WorktreesView(eng)
    renderer = cast(WorktreesRenderer, view)
    render_row = cast(
        Callable[[_Record, int, tuple[str, int] | None, int,
                  list[tuple[str, str, int, str]], None, None, bool], Text],
        view._row_text,
    )
    rec = {"id": "wt-1", "id4": "wt-1", "state": "wip", "title": "t",
           "age": "1h", "used": "1h", "sess": "·", "sess_turns": "-/0",
           "claims_summary": ""}
    cols = [("id4", "id", 4, "l")]

    plain_alt = render_row(rec, 0, None, 20, cols, None, None, True)
    styles_alt = {span.style for span in plain_alt.spans}
    assert C_ALT_BG in styles_alt

    plain_no_alt = render_row(rec, 0, None, 20, cols, None, None, False)
    assert C_ALT_BG not in {span.style for span in plain_no_alt.spans}

    focused_alt = render_row(rec, 0, ("L", 0), 20, cols, None, None, True)
    assert C_ALT_BG not in {span.style for span in focused_alt.spans}

    detail_alt = renderer._detail_line(rec, 80, alt=True)
    assert C_ALT_BG in {span.style for span in detail_alt.spans}
    detail_no_alt = renderer._detail_line(rec, 80, alt=False)
    assert C_ALT_BG not in {span.style for span in detail_no_alt.spans}


def test_claims_cell_never_mid_value_truncates() -> None:
    """#3307 follow-up (operator feedback): a claims_summary value longer
    than the column's declared width is never ellipsis-clipped mid-value --
    only the WHOLE row is truncated, and only if it doesn't fit the
    terminal at all."""
    from rich.text import Text

    from worktree_manager.production_picker.picker_tui.engine_helpers import row_text

    render_row = cast(Callable[[_Record, list[tuple[str, str, int, str]], int, bool], Text], row_text)

    long_claim = "container agent-containers-standing-desk"
    rec = {"id4": "abcd", "claims_summary": long_claim}
    cols = [("id4", "id", 4, "l"), ("claims_summary", "claims", 12, "l")]

    # Plenty of room: the full value renders, not "container a…".
    t = render_row(rec, cols, 80, False)
    assert long_claim in t.plain
    assert "…" not in t.plain

    # No room at all: the WHOLE ROW truncates at the very end (never
    # mid-value -- the claim's own text is never itself sliced with "…"
    # somewhere in its middle).
    narrow = render_row(rec, cols, 20, False)
    assert narrow.cell_len <= 20
    assert narrow.plain.endswith("…")


def test_claims_cell_renders_real_hyperlinks_from_claims_links() -> None:
    """#3307 follow-up: claims_links (engine-computed [{label,url}]) builds
    a real per-claim hyperlink span, falling back to the plain
    claims_summary string when absent (an older engine or another pivot)."""
    from rich.text import Text

    from worktree_manager.production_picker.picker_tui.engine_helpers import row_text

    render_row = cast(Callable[[_Record, list[tuple[str, str, int, str]], int, bool], Text], row_text)

    cols = [("id4", "id", 4, "l"), ("claims_summary", "claims", 20, "l")]
    with_links = {
        "id4": "abcd",
        "claims_summary": "PR #83",
        "claims_links": [{"label": "PR #83",
                           "url": "https://github.com/acme/sample/pull/83"}],
    }
    t = render_row(with_links, cols, 80, False)
    link_styles = [cast(str, span.style) for span in t.spans if "link " in str(span.style)]
    assert any("https://github.com/acme/sample/pull/83" in s for s in link_styles)

    without_links = {"id4": "abcd", "claims_summary": "PR #83"}
    t2 = render_row(without_links, cols, 80, False)
    assert "PR #83" in t2.plain
    assert not any("link " in str(span.style) for span in t2.spans)


def test_fitted_columns_reserves_room_for_drop_indicator() -> None:
    """Regression: the flex (``title``) column absorbs 100% of any remaining
    width by design, so a caller that simply computed
    ``dropped = len(reg.columns) - len(fitted)`` and rendered ``_column_header``
    with it would ALWAYS get zero spare width when anything was dropped --
    the ``+N`` indicator would never actually be visible in practice. When a
    column is dropped, ``_fitted_columns`` must leave the caller's later
    ``_column_header`` call room to show it."""
    from worktree_manager.production_picker.picker_tui.pivots import Column

    inst = _column_render_holder()
    reg = types.SimpleNamespace(columns=(
        Column(key="title", header="TITLE", width=None, priority=1),
        Column(key="id", header="ID", width=8, priority=2),
        Column(key="artifacts", header="ARTIFACTS", width=20, priority=8),
    ))
    width = 20
    fitted = inst._fitted_columns(reg, width)
    dropped = len(reg.columns) - len(fitted)
    assert dropped > 0

    header = inst._column_header(fitted, width, dropped)
    assert f"+{dropped}" in header.plain
    assert header.cell_len == width


def test_registered_pivot_narrow_width_renders_drop_indicator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: a real ``PickerApp`` render of a columns pivot at a width too
    narrow for every declared column shows the ``+N`` drop indicator in the
    rendered header row -- not just in the two unit tests above."""
    import json as _json

    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod

    d = tmp_path / "pivots"
    d.mkdir()
    manifest = {
        "label": "CodeSpaces",
        "after": "Worktrees",
        "list": [sys.executable],
        "entry": {"id": "id", "title": "display"},
        "columns": [
            {"key": "display", "header": "TITLE"},
            {"key": "id", "header": "ID", "width": 8},
            {"key": "status", "header": "STATE", "width": 10},
            {"key": "cores", "header": "CORES", "width": 10},
        ],
    }
    (d / "agent-codespaces.json").write_text(_json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows = [{"id": "cs1", "display": "my-feature", "status": "RUNNING", "cores": 32}]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        # A narrow render width forces the fit algorithm to drop columns.
        async with app.run_test(size=(40, 30)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            reg = scr.registered_pivots[0]
            scr._pivot_runtimes[reg.name] = _FakeRuntime(rows)
            scr.htab = scr.htabs.index("CodeSpaces")
            scr.sel = cast(Callable[[], tuple[str, int]], scr.default_sel)()
            scr.refresh()
            await pilot.pause()

            plain = pcap.screen_to_text(scr)
            assert "TITLE" in plain
            assert "+" in plain  # the column-drop indicator rendered somewhere

    asyncio.run(run())


def test_screenshot_pivot_selection_and_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The snapshot tool can target a specific pivot and wait for its registered
    ``list`` to load, so a headless capture shows the CodeSpaces tab with real
    rows (not the default Worktrees tab, not a 'loading…' spinner)."""
    import json as _json
    import sys as _sys

    from worktree_manager.production_picker.picker_tui import capture as _cap
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod

    d = tmp_path / "pivots"
    d.mkdir()
    # A CodeSpaces columns+summary manifest whose `list` prints a fixture payload
    # (so the capture is deterministic + offline -- no live agent-codespaces).
    fixture = tmp_path / "pool.json"
    fixture.write_text(_json.dumps({
        "entries": [
            {"id": "cs-alpha", "name": "cs-alpha", "repo": "web-cs",
             "disposition": "in-use", "cores": "32", "holder": "eff-a@dev6"},
        ],
        "summary": {"spent_cores": 32, "total_cores": 64, "headroom_cores": 32,
                    "running_count": 1, "total_count": 1, "note": ""},
    }), encoding="utf-8")
    manifest = {
        "label": "CodeSpaces",
        "after": "Worktrees",
        "list": [_sys.executable, "-c",
                 f"import sys;sys.stdout.write(open(r'{fixture}').read())"],
        "columns": [
            {"key": "name", "header": "codespace", "width": 24},
            {"key": "disposition", "header": "state", "width": 10},
            {"key": "cores", "header": "cores", "width": 5, "align": "r"},
            {"key": "holder", "header": "holder", "width": 16},
        ],
        "summary": "{spent_cores}/{total_cores} cores \u00b7 {headroom_cores} free",
    }
    (d / "agent-codespaces.json").write_text(_json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    caps = _cap.capture(_fixture_source(), pivot="CodeSpaces", wait_pivot=5.0)
    text = caps["text"]
    # Landed on the CodeSpaces tab and rendered the fixture row + summary.
    assert "CODESPACE" in text
    assert "cs-alpha" in text
    assert "in-use" in text
    assert "eff-a@dev6" in text
    assert "32/64 cores" in text


def test_registered_pivot_account_scope_and_subtitle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An account-scoped columns pivot with a subtitle field: the header counts
    items ('N codespaces', not 'on <machine>') and each row gets a dim second
    metadata line from the subtitle field."""
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod

    d = tmp_path / "pivots"
    d.mkdir()
    manifest = {
        "label": "CodeSpaces",
        "after": "Worktrees",
        "scope": "account",
        "list": [sys.executable],
        "entry": {"id": "id", "title": "display", "subtitle": "subtitle"},
        "columns": [
            {"key": "display", "header": "codespace", "width": 22},
            {"key": "disposition", "header": "state", "width": 10},
        ],
        "summary": "{spent_cores}/{total_cores} cores",
    }
    import json as _json
    (d / "agent-codespaces.json").write_text(_json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows = [
        {"id": "held", "display": "my-feature", "disposition": "in-use",
         "subtitle": "held · claimed by eff-a on dev6"},
        {"id": "free", "display": "free", "disposition": "idle", "subtitle": ""},
    ]
    summary: dict[str, object] = {"spent_cores": 32, "total_cores": 64}
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            reg = scr.registered_pivots[0]
            scr._pivot_runtimes[reg.name] = _FakeRuntimeSummary(rows, summary)
            scr.htab = scr.htabs.index("CodeSpaces")
            scr.sel = cast(Callable[[], tuple[str, int]], scr.default_sel)()
            scr.refresh()
            await pilot.pause()

            plain = pcap.screen_to_text(scr)
            # Account-scoped header counts items, not "on <machine>".
            assert "2 codespaces" in plain
            assert "codespaces on" not in plain.lower()
            # Friendly names + the subtitle second line for the held row.
            assert "my-feature" in plain
            assert "claimed by eff-a on dev6" in plain

    asyncio.run(run())

def test_registered_pivot_action_menu_runs_and_invalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod

    d = tmp_path / "pivots"
    d.mkdir()
    _write_tasks_manifest(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows = [{"id": "t1", "title": "First task", "target_worktree": "wt-a",
             "repo_name": "repoA", "labels": ["handoff"]}]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            rt = _seed_fake_tasks(scr, rows)
            scr.htab = scr.htabs.index("Tasks")
            # Focus the first task row.
            scr.sel = ("T", 0)
            await pilot.pause()

            # Enter opens the action sub-menu (ModalScreen) with the manifest's
            # actions.
            await _open_task_menu_and_wait(scr, pilot, row=0)
            menu = _task_menu(scr)
            assert menu is not None
            assert [a.label for a in menu._actions] == [
                "Open into a CLI session", "Abandon"]
            # NF1: the action list is a native, focused Textual OptionList.
            from textual.widgets import OptionList
            assert menu.query_one(OptionList).has_focus

            # Select "Abandon" (idx 1): it declares `confirm: true`, so it
            # must NOT run yet -- an ActionConfirmScreen gate opens first.
            from worktree_manager.production_picker.picker_tui.engine import (
                ActionConfirmScreen,
                FocusGroup,
            )

            await pilot.press("down")
            await pilot.press("enter")
            await _wait_for_confirm_screen(app, pilot)
            assert isinstance(app.screen, ActionConfirmScreen)
            assert not rt.actions
            group = app.screen.query_one(FocusGroup)
            assert group.value == "cancel"   # Cancel is the initial choice
            await pilot.press("left")        # Cancel -> Confirm
            assert group.value == "confirm"
            await pilot.press("enter")
            await pilot.pause()
            assert not _task_menu_open(scr)
            assert not isinstance(app.screen, ActionConfirmScreen)
            assert rt.actions and rt.actions[0][0] == "abandon"
            # Placeholders resolved: {task_id} -> the entry id.
            _key, ctx = rt.actions[0]
            assert ctx["task_id"] == "t1"
            assert ctx["machine"] == "anomalous-potato"
            assert rt.invalidated is True

    asyncio.run(run())


def test_registered_pivot_action_confirm_gate_cancel_is_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The confirm gate's own Cancel path (#6044): a `confirm: true` task
    action's Cancel choice must not run the action and must leave the
    task menu closed -- the row is untouched."""
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod
    from worktree_manager.production_picker.picker_tui.engine import (
        ActionConfirmScreen,
    )

    d = tmp_path / "pivots"
    d.mkdir()
    _write_tasks_manifest(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows = [{"id": "t1", "title": "First task", "target_worktree": "wt-a",
             "repo_name": "repoA", "labels": ["handoff"]}]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            rt = _seed_fake_tasks(scr, rows)
            scr.htab = scr.htabs.index("Tasks")
            scr.sel = ("T", 0)
            await pilot.pause()

            await _open_task_menu_and_wait(scr, pilot, row=0)
            menu = _task_menu(scr)
            assert menu is not None
            from textual.widgets import OptionList
            assert menu.query_one(OptionList).has_focus

            await pilot.press("down")        # highlight "Abandon"
            await pilot.press("enter")
            await _wait_for_confirm_screen(app, pilot)
            assert isinstance(app.screen, ActionConfirmScreen)

            await pilot.press("enter")       # activate the initial "Cancel"
            await pilot.pause()
            assert not isinstance(app.screen, ActionConfirmScreen)
            assert not _task_menu_open(scr)
            assert not rt.actions
            assert rt.invalidated is False

    asyncio.run(run())


def test_progress_action_stream_key_closes_and_cancels(monkeypatch: pytest.MonkeyPatch) -> None:
    """D4 unit: _key_progress on an action-stream run closes a finished run and
    cancels a running one (invoking the recorded cancel callback)."""
    from worktree_manager.production_picker.picker_tui import engine as eng_mod

    scr = eng_mod.PickerScreen.__new__(eng_mod.PickerScreen)
    scr.debug = ""
    scr.sel = ("T", 0)
    monkeypatch.setattr(scr, "stops", lambda: [("T", 0)])
    # Finished run: Enter closes it, clearing progress.
    scr.progress = {"kind": "action-stream", "verb": "Recycle", "done": True,
                    "msg": "recycled", "error": "", "cancel": lambda: None,
                    "items": []}
    cast(Callable[[str], None], scr._key_progress)("enter")
    assert scr.progress is None
    assert "Recycle done" in scr.debug

    # Running run: Esc cancels, invoking the cancel callback + clearing progress.
    cancelled = {"v": False}
    scr.progress = {"kind": "action-stream", "verb": "Recycle", "done": False,
                    "msg": "working", "error": "",
                    "cancel": lambda: cancelled.__setitem__("v", True),
                    "items": []}
    cast(Callable[[str], None], scr._key_progress)("escape")
    assert cancelled["v"] is True
    assert scr.progress is None
    assert "cancelled" in scr.debug


@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
def test_registered_pivot_progress_action_streams_into_modal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    """D4 integration: a `progress: true` pivot action streams its NDJSON progress
    into the live ProgressScreen (action-stream kind), reaching done."""
    import json
    import sys

    from rich.panel import Panel
    from rich.text import Text
    from textual.widgets import Static

    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod
    from worktree_manager.production_picker.picker_tui.engine_live_screens import ProgressScreen
    from worktree_manager.production_picker.picker_tui.pivot_manifest import PivotAction, RegisteredPivot

    script = tmp_path / "recycle.py"
    release = tmp_path / "release"
    script.write_text(
        "import sys, json, time\n"
        "from pathlib import Path\n"
        "def emit(o):\n"
        "    sys.stdout.write(json.dumps(o)+'\\n'); sys.stdout.flush()\n"
        "if sys.argv[1] == 'list':\n"
        "    print('[]'); raise SystemExit(0)\n"
        "emit({'type':'progress','pct':10,'msg':'draining'})\n"
        "while not Path(sys.argv[2]).exists(): time.sleep(0.01)\n"
        "emit({'type':'progress','pct':100,'msg':'gone'})\n"
        "emit({'type':'error','message':'rejected'} if sys.argv[1] == 'failure'\n"
        "     else {'type':'done','message':'recycled'})\n",
        encoding="utf-8",
    )
    d = tmp_path / "pivots"
    d.mkdir()
    manifest = {
        "label": "Pool",
        "after": "Worktrees",
        "list": [sys.executable, str(script), "list"],
        "entry": {"id": "id", "title": "display"},
        "actions": [
            {"key": "recycle", "label": "Recycle", "progress": True,
             "run": [sys.executable, str(script), outcome, str(release)]},
        ],
    }
    (d / "pool.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows = [{"id": "old", "display": "stale box", "disposition": "stale"}]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            scr.htab = scr.htabs.index("Pool")
            await pilot.pause()
            reg = cast(Callable[[], RegisteredPivot | None], scr._reg_pivot)()
            assert reg is not None
            # A real runtime (not the _FakeRuntime) so run_action_stream exists.
            from worktree_manager.production_picker.picker_tui import tasks as tasks_mod
            results: list[tuple[bool, str]] = []
            readers: list[threading.Thread] = []

            class Runtime(tasks_mod.RegisteredPivotRuntime):
                def run_action_stream(
                    self,
                    action: PivotAction,
                    ctx: Mapping[str, object],
                    on_frame: Callable[[float | None, str], None],
                    should_cancel: Callable[[], bool] | None = None,
                ) -> tuple[bool, str]:
                    readers.append(threading.current_thread())
                    result = super().run_action_stream(action, ctx, on_frame, should_cancel)
                    results.append(result)
                    return result

            rt = scr._pivot_runtimes[reg.name] = Runtime(reg)
            try:
                run_action = cast(
                    Callable[[RegisteredPivot, PivotAction, _Record], None], scr._run_task_action,
                )
                run_action(reg, reg.actions[0], rows[0])
                for _ in range(200):
                    await pilot.pause()
                    if scr.progress and scr.progress.get("msg") == "draining":
                        break
                    await asyncio.sleep(0.01)
                assert isinstance(app.screen, ProgressScreen)
                assert scr.progress["msg"] == "draining" and not scr.progress["done"]
                panel = cast(Panel, app.screen.query_one("#progress", Static).content)
                assert "draining" in cast(Text, panel.renderable).plain
                if outcome == "cancel":
                    await pilot.press("escape")
                    assert scr.progress is None and "cancelled" in scr.debug
                else:
                    release.touch()
                for _ in range(200):
                    await pilot.pause()
                    if results and (outcome == "cancel" or scr.progress["done"]):
                        break
                    await asyncio.sleep(0.01)
                assert results == [
                    (True, "recycled") if outcome == "success"
                    else (False, "rejected" if outcome == "failure" else "cancelled")
                ]
                if outcome != "cancel":
                    assert scr.progress["pct"] == 100.0
                    assert scr.progress["error"] == ("rejected" if outcome == "failure" else "")
                    panel = cast(Panel, app.screen.query_one("#progress", Static).content)
                    text = cast(Text, panel.renderable).plain
                    assert ("rejected" if outcome == "failure" else "recycled") in text
                    assert "Close" in text
                    await pilot.press("enter")
                    assert scr.progress is None
            finally:
                release.touch()
                rt.close()
                for reader in readers:
                    reader.join(5)
                    assert not reader.is_alive()
                assert rt._procs == []

    asyncio.run(run())


def test_registered_pivot_conditional_actions_filter_by_when(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D3: a pivot action's `when` gate hides the verb for rows that don't match
    and shows it for rows that do -- so the sub-menu is row-specific."""
    import json
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod

    d = tmp_path / "pivots"
    d.mkdir()
    manifest = {
        "label": "Pool",
        "after": "Worktrees",
        "list": [sys.executable],
        "entry": {"id": "id", "title": "display"},
        "actions": [
            {"key": "info", "label": "Details",
             "run": [sys.executable, "{id}"]},
            {"key": "release", "label": "Release",
             "run": [sys.executable, "{id}"],
             "when": {"disposition": "in-use"}},
            {"key": "recycle", "label": "Recycle",
             "run": [sys.executable, "{id}"],
             "when": {"disposition": ["stale", "clean"]}},
        ],
    }
    (d / "pool.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows = [
        {"id": "held", "display": "in-use box", "disposition": "in-use"},
        {"id": "old", "display": "stale box", "disposition": "stale"},
    ]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            _seed_fake_tasks(scr, rows)
            scr.htab = scr.htabs.index("Pool")

            # Row 0 (in-use): Details + Release, NOT Recycle.
            scr.sel = ("T", 0)
            await pilot.pause()
            await _open_task_menu_and_wait(scr, pilot, row=0)
            menu = _task_menu(scr)
            assert menu is not None
            assert [a.label for a in menu._actions] == ["Details", "Release"]
            await pilot.press("escape")
            await pilot.pause()

            # Row 1 (stale): Details + Recycle, NOT Release.
            scr.sel = ("T", 1)
            await pilot.pause()
            await _open_task_menu_and_wait(scr, pilot, row=1)
            menu = _task_menu(scr)
            assert menu is not None
            assert [a.label for a in menu._actions] == ["Details", "Recycle"]

    asyncio.run(run())


def test_registered_pivot_create_action_button_appears_and_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase B engine wiring: a pivot that declares ``create_action`` gets a
    data-driven "New …" button (the BTN stop/row); a pivot that doesn't
    (``_write_tasks_manifest``, no ``create_action`` key) gets none -- the
    gap the effort doc's Journal flagged (``button_set()`` returned ``[]`` for
    every registered pivot, unconditionally)."""
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod

    d = tmp_path / "pivots"
    d.mkdir()
    _write_tasks_manifest_with_create(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            scr.htab = scr.htabs.index("Tasks")
            await pilot.pause()
            assert cast(Callable[[], list[str]], scr.button_set)() == ["NC"]
            assert ("BTN", 0) in cast(Callable[[], list[tuple[str, int]]], scr.stops)()

    asyncio.run(run())

    d2 = tmp_path / "pivots-no-create"
    d2.mkdir()
    _write_tasks_manifest(d2)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d2))
    src2 = _fixture_source()

    async def run_absent() -> None:
        app = PickerApp(src2, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            scr.htab = scr.htabs.index("Tasks")
            await pilot.pause()
            assert cast(Callable[[], list[str]], scr.button_set)() == []
            assert ("BTN", 0) not in cast(Callable[[], list[tuple[str, int]]], scr.stops)()

    asyncio.run(run_absent())


def test_registered_pivot_create_action_opens_and_submits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The data-driven "New …" button opens ``CreateActionScreen`` built from
    the manifest's static ``create_action.fields``; Confirm substitutes
    ``{field.<name>}`` tokens into ``run`` and executes it via the pivot
    runtime -- the exact same single-subprocess ``format_form_template`` +
    ``run_resolved`` path the row-scoped ``kind:"form"`` action already uses
    (no new orchestration needed at the picker layer)."""
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod
    from worktree_manager.production_picker.picker_tui.engine import (
        CreateActionScreen,
        _AutoExpandTextArea,
    )
    from textual.widgets import Input

    d = tmp_path / "pivots"
    d.mkdir()
    _write_tasks_manifest_with_create(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows = [{"id": "t1", "title": "existing task"}]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            rt = _seed_fake_tasks(scr, rows)
            scr.htab = scr.htabs.index("Tasks")

            scr.sel = ("BTN", 0)
            await pilot.pause()
            cast(Callable[[], None], scr._activate)()
            await pilot.pause()
            assert isinstance(app.screen, CreateActionScreen)
            screen = app.screen
            # Two fields -> TabbedContent; q-0 (text) then q-1 (textarea). Both
            # the real documented keyboard flow (Ctrl+Right to switch tabs,
            # Enter to accept + advance) work for a text field too.
            screen.query_one("#q-0", Input).value = "Fix the flaky test"
            await pilot.press("ctrl+right")      # text tab -> textarea tab
            await pilot.pause()
            screen.query_one("#q-1", _AutoExpandTextArea).text = "investigate and fix it"
            await pilot.press("enter")          # advance textarea -> button row
            await pilot.pause()
            await pilot.press("enter")          # activate Create (confirm=False)
            await pilot.pause()

            assert rt.resolved == [
                str(Path(sys.executable).absolute()), "create", "Fix the flaky test",
                "--prompt", "investigate and fix it",
            ]
            assert rt.invalidated is True

    asyncio.run(run())


def test_registered_pivot_create_action_resolves_dynamic_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase B item 3: a ``create_action`` field declaring ``options_command``
    has its options resolved LIVE (off the render flow, via ``_run_bg``)
    right before the modal opens -- the modal must not appear until the
    subprocess result lands, and must then show those live values, not an
    empty/static list."""
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod
    from worktree_manager.production_picker.picker_tui.engine import CreateActionScreen

    d = tmp_path / "pivots"
    d.mkdir()
    _write_tasks_manifest_with_dynamic_create(
        d, options_py_expr="import json; print(json.dumps(['alpha', 'beta']))"
    )
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows = [{"id": "t1", "title": "existing task"}]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            _seed_fake_tasks(scr, rows)
            scr.htab = scr.htabs.index("Tasks")

            scr.sel = ("BTN", 0)
            await pilot.pause()
            cast(Callable[[], None], scr._activate)()
            # The subprocess runs off-thread -- give it a bounded number of
            # pump cycles to land its call_from_thread callback, mirroring
            # the project's existing _bg_threads-draining pattern. The
            # deadline is deliberately wider than OPTIONS_COMMAND_TIMEOUT
            # (5s) -- under full-suite CPU contention, spawning the child
            # interpreter itself can approach that bound.
            deadline = time.monotonic() + 15
            while (
                not isinstance(app.screen, CreateActionScreen) or not app.screen.is_mounted
            ) and time.monotonic() < deadline:
                await pilot.pause()
            assert isinstance(app.screen, CreateActionScreen)
            assert app.screen.is_mounted
            await pilot.pause()
            screen = app.screen
            criteria_field = next(q for q in screen._q if q["name"] == "criteria")
            assert criteria_field["options"] == ["alpha", "beta"]

    asyncio.run(run())


def test_registered_pivot_create_action_dynamic_options_failure_degrades_to_free_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing/empty ``options_command`` must never block the modal from
    opening -- the field degrades to its forced ``allow_other`` free-text
    fallback (empty ``options``), exactly the contract
    ``pivot_create_action.parse_create_action`` establishes."""
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod
    from worktree_manager.production_picker.picker_tui.engine import CreateActionScreen

    d = tmp_path / "pivots"
    d.mkdir()
    _write_tasks_manifest_with_dynamic_create(
        d, options_py_expr="import sys; sys.exit(1)"
    )
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows = [{"id": "t1", "title": "existing task"}]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _fixture_local_index(scr)
            _seed_fake_tasks(scr, rows)
            scr.htab = scr.htabs.index("Tasks")

            scr.sel = ("BTN", 0)
            await pilot.pause()
            cast(Callable[[], None], scr._activate)()
            deadline = time.monotonic() + 15
            while (
                not isinstance(app.screen, CreateActionScreen) or not app.screen.is_mounted
            ) and time.monotonic() < deadline:
                await pilot.pause()
            assert isinstance(app.screen, CreateActionScreen)
            assert app.screen.is_mounted
            await pilot.pause()
            screen = app.screen
            criteria_field = next(q for q in screen._q if q["name"] == "criteria")
            assert criteria_field["options"] == []
            assert criteria_field["allow_other"] is True

    asyncio.run(run())


class _SectionPickerModel(Protocol):
    """Typed view of the legacy picker navigation and record mixins."""

    def local_index(self) -> int: ...
    def list_records(self) -> list[_Record]: ...
    def stops(self) -> list[tuple[str, int]]: ...
    def default_sel(self) -> tuple[str, int]: ...
    def _left_pivots(self) -> list[int]: ...
    def _config_pivots(self) -> list[int]: ...
    def _kind(self) -> str: ...
    def _switch_pivot(self, direction: int) -> None: ...
    def _rotate_machine(self, direction: int) -> None: ...
    def _wt_track_focus(self) -> None: ...
    def _row_key(self, record: _Record) -> str | None: ...


def _section_model(screen: PickerScreen) -> _SectionPickerModel:
    return cast(_SectionPickerModel, screen)


class _SectionPickerActions(Protocol):
    """Typed view of the legacy action dispatch methods this section drives."""

    def _activate(self) -> None: ...
    def _open_submenu(self) -> None: ...
    def _activate_config_section(self) -> None: ...


def _section_actions(screen: PickerScreen) -> _SectionPickerActions:
    return cast(_SectionPickerActions, screen)


def _section_task_dispatch(
    screen: PickerScreen,
) -> tuple[str, Callable[[str, _Record], None]]:
    from worktree_manager.production_picker.picker_tui.engine_regions import RegionHost
    from worktree_manager.production_picker.picker_tui.pivot_manifest import PivotAction, RegisteredPivot

    reg = cast(RegionHost, screen)._reg_pivot()
    assert reg is not None
    actions = {action.key: action for action in reg.actions}
    dispatch = cast(
        Callable[[RegisteredPivot, PivotAction, _Record], None], screen._run_task_action,
    )

    def run_action(key: str, record: _Record) -> None:
        dispatch(reg, actions[key], record)

    return reg.name, run_action


def test_registered_pivot_create_action_cancel_does_not_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Escape (or the Cancel button) dismisses with ``None`` -- the pivot
    runtime never runs anything, mirroring the Bare/No-Mux/Anchor "nothing to
    submit" skip paths elsewhere in this effort."""
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod
    from worktree_manager.production_picker.picker_tui.engine import CreateActionScreen

    d = tmp_path / "pivots"
    d.mkdir()
    _write_tasks_manifest_with_create(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows: list[_Record] = [{"id": "t1", "title": "existing task"}]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            rt = _seed_fake_tasks(scr, rows)
            scr.htab = scr.htabs.index("Tasks")

            scr.sel = ("BTN", 0)
            await pilot.pause()
            _section_actions(scr)._activate()
            await pilot.pause()
            assert isinstance(app.screen, CreateActionScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, CreateActionScreen)
            assert not hasattr(rt, "resolved")

    asyncio.run(run())


def test_registered_pivot_create_action_confirm_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``create_action.confirm: true`` shows an inline are-you-sure before the
    collected values are actually dismissed/submitted -- Cancel on that
    prompt returns to the fields with nothing lost; Create on it submits."""
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod
    from worktree_manager.production_picker.picker_tui.engine import (
        CreateActionScreen,
        FocusGroup,
    )
    from textual.widgets import Input

    d = tmp_path / "pivots"
    d.mkdir()
    _write_tasks_manifest_with_create(d, confirm=True)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows: list[_Record] = [{"id": "t1", "title": "existing task"}]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            rt = _seed_fake_tasks(scr, rows)
            scr.htab = scr.htabs.index("Tasks")

            scr.sel = ("BTN", 0)
            await pilot.pause()
            _section_actions(scr)._activate()
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, CreateActionScreen)
            screen.query_one("#q-0", Input).value = "A title"
            await pilot.press("ctrl+right")      # text tab -> textarea tab
            await pilot.pause()
            await pilot.press("enter")          # textarea -> button row
            await pilot.press("enter")          # activate Create -> confirm gate
            await pilot.pause()
            # Still the same screen instance (inline prompt, no second push),
            # and nothing has run yet.
            assert app.screen is screen
            assert not hasattr(rt, "resolved")
            group = screen.query_one("#create-confirm-prompt-buttons", FocusGroup)
            assert group.value == "no"          # Cancel is the initial choice

            # Exercise the Cancel path FIRST: activating the initial "Cancel"
            # choice must return to the fields -- the screen stays open, the
            # confirm prompt is gone, nothing ran, and the title typed
            # earlier is still there (nothing was lost).
            await pilot.press("enter")          # activate Cancel ("no")
            await pilot.pause()
            assert app.screen is screen
            assert not screen._confirming
            assert not hasattr(rt, "resolved")
            assert screen.query_one("#q-0", Input).value == "A title"

            # Re-trigger Create -> confirm gate, this time actually confirm.
            await pilot.press("enter")          # activate Create -> confirm gate
            await pilot.pause()
            group = screen.query_one("#create-confirm-prompt-buttons", FocusGroup)
            assert group.value == "no"          # still starts on Cancel
            await pilot.press("left")           # Cancel -> Create ("yes")
            assert group.value == "yes"
            await pilot.press("enter")
            await pilot.pause()
            assert not isinstance(app.screen, CreateActionScreen)
            assert rt.resolved == [
                str(Path(sys.executable).absolute()), "create", "A title",
                "--prompt", "",
            ]

    asyncio.run(run())


def _write_steering_manifest(directory: Path) -> None:
    """A Tasks manifest with the A5 steering card + form actions, gated to
    awaiting-steer rows (mirrors the shipped agent-dispatch pivot)."""
    import json
    manifest = {
        "label": "Tasks",
        "after": "Worktrees",
        "list": [sys.executable],
        "entry": {"id": "id", "title": "title"},
        "actions": [
            {"key": "card", "label": "View card", "kind": "card",
             "when": {"awaiting_steer": True}},
            {"key": "steer", "label": "Steer", "kind": "form",
             "fields_from": "card.request_input",
             "title_from": "card.title", "body_from": "card.body",
             "run": [sys.executable, "steer", "submit", "{task_id}", "{fields}"],
             "when": {"awaiting_steer": True}},
            {"key": "abandon", "label": "Abandon",
             "run": [sys.executable, "{task_id}"]},
        ],
    }
    (directory / "agent-dispatch.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_steering_card_and_form_actions_gate_and_drive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A5 end-to-end wiring through the real PickerScreen: the card + form verbs
    appear only on an awaiting-steer row; activating them opens the native card
    detail / elicitation modals; submitting the form runs the substituted steer
    argv via the runtime (no verdict path)."""
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod
    from worktree_manager.production_picker.picker_tui.engine import (
        PivotCardScreen,
        PivotFormScreen,
        _AutoExpandTextArea,
    )

    d = tmp_path / "pivots"
    d.mkdir()
    _write_steering_manifest(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))
    monkeypatch.setenv("AGENT_WORKTREES_STEER_DRAFTS", str(tmp_path / "drafts"))

    rows: list[_Record] = [
        {"id": "t1", "title": "PR 123", "task_id": "t1", "awaiting_steer": True,
         "card": {"title": "Review PR 123", "status": "recommend post-approved",
                  "body": "The full review.",
                  "request_input": [
                      {"name": "feedback", "type": "textarea"},
                      {"name": "decision", "type": "choice",
                       "options": ["revise", "post-approved"]}]}},
        {"id": "t2", "title": "PR 999", "task_id": "t2", "awaiting_steer": False},
    ]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            rt = _seed_fake_tasks(scr, rows)
            scr.htab = scr.htabs.index("Tasks")

            # Awaiting-steer row: Card + Steer are shown (plus Abandon).
            scr.sel = ("T", 0)
            await pilot.pause()
            await _open_task_menu_and_wait(scr, pilot, row=0)
            menu = _task_menu(scr)
            assert menu is not None
            assert [a.label for a in menu._actions] == ["View card", "Steer", "Abandon"]
            await pilot.press("escape")
            await pilot.pause()

            # Non-awaiting row: only Abandon (card/steer gated out).
            scr.sel = ("T", 1)
            await pilot.pause()
            await _open_task_menu_and_wait(scr, pilot, row=1)
            menu = _task_menu(scr)
            assert menu is not None
            assert [a.label for a in menu._actions] == ["Abandon"]
            await pilot.press("escape")
            await pilot.pause()

            _, run_action = _section_task_dispatch(scr)

            # View card -> opens the read-only card modal.
            run_action("card", rows[0])
            await pilot.pause()
            assert isinstance(app.screen, PivotCardScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, PivotCardScreen)

            # Steer -> opens the redesigned docked form; fill + Confirm runs the
            # {fields}-expanded steer argv (all questions submitted).
            run_action("steer", rows[0])
            await pilot.pause()
            assert isinstance(app.screen, PivotFormScreen)
            form = app.screen
            form.query_one("#q-0", _AutoExpandTextArea).text = "ship it"
            await pilot.pause()
            form._confirm()
            await pilot.pause()

            assert rt.resolved == [
                str(Path(sys.executable).absolute()), "steer", "submit", "t1",
                "--field", "feedback=ship it",
                "--field", "decision=revise",
            ]

    asyncio.run(run())


def test_steer_submit_is_offloaded_off_the_render_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 3c UI-thread boundary: the Confirm subprocess (agent-dispatch
    steer submit) must NOT block the Textual event loop.

    It runs on a background worker via ``_run_bg``, so the UI stays live during
    the coordinator round-trip. Proven deterministically with a runtime whose
    ``run_resolved`` blocks on an Event: right after Confirm the submit has NOT
    run yet (deferred to the worker) and the status line shows the working
    marker -- the loop was NOT blocked by the 5s gate. Releasing the gate lets
    the worker finish and apply on the loop.
    """
    import threading
    from collections.abc import Sequence

    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod
    from worktree_manager.production_picker.picker_tui.engine import (
        PivotFormScreen,
        _AutoExpandTextArea,
    )

    d = tmp_path / "pivots"
    d.mkdir()
    _write_steering_manifest(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))
    monkeypatch.setenv("AGENT_WORKTREES_STEER_DRAFTS", str(tmp_path / "drafts"))
    rows: list[_Record] = [
        {"id": "t1", "title": "PR 123", "task_id": "t1", "awaiting_steer": True,
         "card": {"title": "Review PR 123", "status": "rec", "body": "b",
                  "request_input": [
                      {"name": "feedback", "type": "textarea"},
                      {"name": "decision", "type": "choice",
                       "options": ["revise", "post-approved"]}]}},
    ]
    src = _fixture_source()

    class _GatedRuntime(_FakeRuntime):
        def __init__(self, rows: list[_Record]) -> None:
            super().__init__(rows)
            self.gate = threading.Event()
            self.delivery_argv: list[str] | None = None

        def run_resolved(
            self, argv: Sequence[str], *, preserve_output: bool = False,
            scopes: Sequence[str] | None = (),
        ) -> tuple[bool, str]:
            self.gate.wait(5)          # block as a slow coordinator round-trip would
            self.delivery_argv = list(argv)
            return (True, "done")

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            scr.htab = scr.htabs.index("Tasks")
            await pilot.pause()
            name, run_action = _section_task_dispatch(scr)
            rt = _GatedRuntime(rows)
            scr._pivot_runtimes[name] = rt
            run_action("steer", rows[0])
            await pilot.pause()
            assert isinstance(app.screen, PivotFormScreen)
            form = app.screen
            form.query_one("#q-0", _AutoExpandTextArea).text = "ship it"
            await pilot.pause()
            form._confirm()
            await pilot.pause()
            # Offloaded: the blocking submit has NOT run (gate closed), and the
            # loop was not frozen by the 5s wait -- the footer shows the animated
            # busy spinner (_busy_label set) instead of a static line.
            assert rt.delivery_argv is None, "submit ran inline on the UI thread (froze)"
            assert scr._busy_label is not None
            # Release the gate; the worker finishes and applies on the loop.
            rt.gate.set()
            for _ in range(200):
                await pilot.pause()
                await asyncio.sleep(0.02)
                if rt.delivery_argv is not None:
                    break
            assert rt.delivery_argv == [
                str(Path(sys.executable).absolute()), "steer", "submit", "t1",
                "--field", "feedback=ship it",
                "--field", "decision=revise",
            ]

    asyncio.run(run())


def test_steer_confirm_shows_blocking_progress_overlay_until_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operator report, 2026-10-07: Confirm used to dismiss straight back to
    the list with only a footer status line as evidence of an in-flight
    delivery -- a slow/hung coordinator round-trip was indistinguishable
    from "it worked" until the result silently landed. Confirm must now show
    a modal progress overlay for the whole round-trip (blocking input, but
    never freezing the render loop -- the submission still runs off-thread),
    staying up to show the done result rather than vanishing the instant the
    background worker finishes.
    """
    import threading
    from collections.abc import Sequence

    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod
    from worktree_manager.production_picker.picker_tui.engine import (
        PivotFormScreen,
        ProgressScreen,
        _AutoExpandTextArea,
    )

    d = tmp_path / "pivots"
    d.mkdir()
    _write_steering_manifest(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))
    monkeypatch.setenv("AGENT_WORKTREES_STEER_DRAFTS", str(tmp_path / "drafts"))
    rows: list[_Record] = [
        {"id": "t1", "title": "PR 123", "task_id": "t1", "awaiting_steer": True,
         "card": {"title": "Review PR 123", "status": "rec", "body": "b",
                  "request_input": [
                      {"name": "feedback", "type": "textarea"},
                      {"name": "decision", "type": "choice",
                       "options": ["revise", "post-approved"]}]}},
    ]
    src = _fixture_source()

    class _GatedRuntime(_FakeRuntime):
        def __init__(self, rows: list[_Record]) -> None:
            super().__init__(rows)
            self.gate = threading.Event()
            self.delivery_argv: list[str] | None = None

        def run_resolved(
            self, argv: Sequence[str], *, preserve_output: bool = False,
            scopes: Sequence[str] | None = (),
        ) -> tuple[bool, str]:
            self.gate.wait(5)
            self.delivery_argv = list(argv)
            return (True, "delivered to coordinator")

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            scr.htab = scr.htabs.index("Tasks")
            await pilot.pause()
            name, run_action = _section_task_dispatch(scr)
            rt = _GatedRuntime(rows)
            scr._pivot_runtimes[name] = rt
            run_action("steer", rows[0])
            await pilot.pause()
            form = app.screen
            assert isinstance(form, PivotFormScreen)
            form.query_one("#q-0", _AutoExpandTextArea).text = "ship it"
            await pilot.pause()
            form._confirm()
            await pilot.pause()

            # The overlay is up WHILE the submission is still gated (in-flight).
            assert rt.delivery_argv is None
            assert isinstance(app.screen, ProgressScreen)
            assert scr.progress is not None
            assert scr.progress["done"] is False

            rt.gate.set()
            for _ in range(200):
                await pilot.pause()
                await asyncio.sleep(0.02)
                if rt.delivery_argv is not None and scr.progress is not None and scr.progress["done"]:
                    break

            # Still up (not auto-dismissed) once delivery succeeds, showing
            # the done state -- the operator sees confirmation, not an
            # instant disappearance.
            assert isinstance(app.screen, ProgressScreen)
            assert scr.progress["done"] is True
            assert not scr.progress["error"]

            # Dismiss it like any other finished action-stream run.
            await pilot.press("enter")
            await pilot.pause()
            assert scr.progress is None

    asyncio.run(run())


def test_steer_confirm_failure_replaces_progress_overlay_with_error_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a failed delivery the in-flight progress overlay hands off to the
    richer, full-detail ``SubmitErrorScreen`` (draft-recovery guidance an
    action-stream run's own terse inline error can't carry) instead of
    showing the bare 'failed' state itself."""
    from collections.abc import Sequence

    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod
    from worktree_manager.production_picker.picker_tui.engine import (
        PivotFormScreen,
        ProgressScreen,
        SubmitErrorScreen,
        _AutoExpandTextArea,
    )

    d = tmp_path / "pivots"
    d.mkdir()
    _write_steering_manifest(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))
    monkeypatch.setenv("AGENT_WORKTREES_STEER_DRAFTS", str(tmp_path / "drafts"))
    rows: list[_Record] = [
        {"id": "t1", "title": "PR 123", "task_id": "t1", "awaiting_steer": True,
         "card": {"title": "Review PR 123", "status": "rec", "body": "b",
                  "request_input": [
                      {"name": "feedback", "type": "textarea"},
                      {"name": "decision", "type": "choice",
                       "options": ["revise", "post-approved"]}]}},
    ]
    src = _fixture_source()

    class _FailingRuntime(_FakeRuntime):
        def run_resolved(
            self, argv: Sequence[str], *, preserve_output: bool = False,
            scopes: Sequence[str] | None = (),
        ) -> tuple[bool, str]:
            return (False, "coordinator unreachable: connection refused")

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            scr.htab = scr.htabs.index("Tasks")
            await pilot.pause()
            name, run_action = _section_task_dispatch(scr)
            rt = _FailingRuntime(rows)
            scr._pivot_runtimes[name] = rt
            run_action("steer", rows[0])
            await pilot.pause()
            form = app.screen
            assert isinstance(form, PivotFormScreen)
            form.query_one("#q-0", _AutoExpandTextArea).text = "ship it"
            await pilot.pause()
            form._confirm()
            for _ in range(200):
                await pilot.pause()
                await asyncio.sleep(0.02)
                if isinstance(app.screen, SubmitErrorScreen):
                    break

            # The overlay was replaced, not stacked under/over.
            assert isinstance(app.screen, SubmitErrorScreen)
            assert not any(isinstance(s, ProgressScreen) for s in app.screen_stack)
            assert scr.progress is None
            assert "coordinator unreachable" in app.screen._detail

    asyncio.run(run())


def test_run_bg_logs_when_waking_the_render_flow_fails(caplog: pytest.LogCaptureFixture) -> None:
    """`_run_bg` must never let a worker's outcome vanish with zero signal.

    The outcome (`_apply`) is always posted into the screen's `Inbox` --
    recorded there regardless of what happens next. But if *waking* the
    render flow to drain it fails (the owning widget/app already torn down,
    ``post_message`` raising for some other exotic reason), the outcome would
    otherwise sit in the inbox forever with nothing to ever drain it, and the
    operator sees nothing change -- no status line update, no error -- for an
    action that may have genuinely succeeded (e.g. a steer submission that
    reached the coordinator). This proves the wake failure is at least
    logged (by ``Inbox.post`` itself) so it is diagnosable, and that the
    outcome is still recorded in the inbox rather than silently dropped.
    """
    import logging as _logging
    import threading as _threading
    import time as _time

    from textual.message import Message
    from worktree_manager.production_picker.picker_tui import engine as engine_mod
    from worktree_manager.production_picker.picker_tui.inbox import Inbox

    class _BrokenOwner:
        def post_message(self, message: Message) -> bool:
            raise RuntimeError("owner already torn down")

    class _Screen:
        inbox: Inbox
        _busy_label: str | None
        _bg_cancel: _threading.Event
        _bg_threads: set[_threading.Thread]

    screen = _Screen()
    screen.inbox = Inbox(_BrokenOwner())
    screen._busy_label = None
    screen._bg_cancel = _threading.Event()
    screen._bg_threads = set()

    run_bg = cast(
        Callable[[_Screen, str, Callable[[], tuple[bool, str]]], None],
        engine_mod.PickerScreen._run_bg,
    )
    with caplog.at_level(_logging.WARNING, logger="agent-worktrees.picker"):
        run_bg(screen, "steer", lambda: (True, "ok"))
        deadline = _time.monotonic() + 2
        while screen._bg_threads and _time.monotonic() < deadline:
            _time.sleep(0.02)
        for _ in range(100):
            if caplog.records:
                break
            _time.sleep(0.02)

    assert any(
        "failed to wake the owning render flow" in r.message
        for r in caplog.records
    )
    # The outcome itself was NOT lost -- it is sitting in the inbox, ready
    # for whatever next drains it (a tick, a retried wake, ...).
    assert len(screen.inbox.pending_slots()) == 1


def test_run_bg_drops_quietly_when_the_picker_already_cancelled_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When ``on_unmount`` has already set ``_bg_cancel`` (the picker itself is
    tearing down -- a launch decision, cancel, or quit), a worker still
    finishing its blocking ``work()`` at that moment must NOT attempt to post
    into the inbox at all, and must NOT log a WARNING: this is an expected,
    intentional exit, not an unforeseen wake failure. Distinguishes this case
    from ``test_run_bg_logs_when_waking_the_render_flow_fails``, which covers
    a genuinely unexpected wake failure."""
    import logging as _logging
    import threading as _threading
    import time as _time

    from worktree_manager.production_picker.picker_tui import engine as engine_mod

    class _FakeApp:
        def __init__(self) -> None:
            self.called = False

        def call_from_thread(self, fn: Callable[[], None]) -> None:
            self.called = True
            fn()

    class _Screen:
        app: _FakeApp
        _busy_label: str | None
        _bg_cancel: _threading.Event
        _bg_threads: set[_threading.Thread]

    screen = _Screen()
    app = _FakeApp()
    screen.app = app
    screen._busy_label = None
    screen._bg_cancel = _threading.Event()
    screen._bg_cancel.set()  # picker already tore down before work() finished
    screen._bg_threads = set()

    run_bg = cast(
        Callable[[_Screen, str, Callable[[], tuple[bool, str]]], None],
        engine_mod.PickerScreen._run_bg,
    )
    with caplog.at_level(_logging.DEBUG, logger="agent-worktrees.picker"):
        run_bg(screen, "steer", lambda: (True, "ok"))
        deadline = _time.monotonic() + 2
        while screen._bg_threads and _time.monotonic() < deadline:
            _time.sleep(0.02)

    assert app.called is False
    assert not any(
        r.levelno >= _logging.WARNING for r in caplog.records
    )


@pytest.mark.parametrize("cancel", [False, True])
def test_actions_menu_liveness_verify_is_offloaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool,
) -> None:
    """Phase 3c UI-thread boundary: the worktree Actions menu opens
    IMMEDIATELY from cached liveness (never frozen).

    It shows a footer spinner while it re-verifies mux/session liveness (a
    cross-process probe) off the render flow, and refines its verbs in place
    when the probe lands. With a gated verify: the menu is already open +
    loading right after ``_open_submenu`` (the loop wasn't frozen by the 5s
    probe); releasing the gate clears the loading state and the verbs are
    refined.
    """
    import threading

    from worktree_manager.production_picker import project_config as _cfg
    from worktree_manager.production_picker import context as _context
    from worktree_manager.production_picker import engine_group_c as _engine_group_c

    src = _fixture_source()
    wt_id = "anomalous-potato-win-20260627-aaaa"
    tdir = tmp_path / "worktrees"
    tdir.mkdir()
    (tdir / f"{wt_id}.yaml").write_text("id: x\n", encoding="utf-8")
    monkeypatch.setattr(_context, "project", lambda: "example")
    gate = threading.Event()
    calls = {"n": 0}
    input_thread = threading.get_ident()

    def _cold_tracking_dir(project: str | None = None) -> Path:
        assert threading.get_ident() != input_thread
        gate.wait(5)
        return tdir

    monkeypatch.setattr(_cfg, "tracking_dir", _cold_tracking_dir)

    def _gated_verify(
        project: str, *, worktree_ids: list[str] | None = None, timeout: float | None = None,
    ) -> types.SimpleNamespace:
        calls["n"] += 1
        return types.SimpleNamespace(
            rows=[{
                "id": wt_id,
                "mux_session": True,
                "mux_attached": True,
                "mux_clients": 1,
                "session_lock_live": True,
            }],
            summary={},
        )

    monkeypatch.setattr(_engine_group_c, "picker_reconcile_local", _gated_verify)

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            scr.refresh()
            await pilot.pause()
            scr.sel = ("L", 0)
            _section_actions(scr)._open_submenu()
            await pilot.pause()
            # Open-first: the menu is ALREADY open (from cached verbs) and marked
            # loading while the gated verify runs on the worker -- the loop was not
            # frozen by the 5s probe, and the verbs are already actionable.
            menu = _sub_menu(scr)
            assert menu is not None, "menu did not open immediately (should be open-first)"
            assert menu._loading is True
            assert ("Open" in menu._actions) or ("Resume" in menu._actions)
            assert calls["n"] == 0
            if cancel:
                await pilot.press("escape")
                await pilot.pause()
                assert _sub_menu(scr) is None
            # Release the gate; the probe completes and the verbs refine in place
            # (loading drops) -- no re-open.
            gate.set()
            if cancel:
                for worker in tuple(scr._bg_threads):
                    await asyncio.to_thread(worker.join, 2)
                await pilot.pause()
                assert _sub_menu(scr) is None
                assert menu._loading
                return
            for _ in range(200):
                await pilot.pause()
                await asyncio.sleep(0.02)
                updated_menu = _sub_menu(scr)
                if updated_menu is not None and not updated_menu._loading:
                    break
            menu = _sub_menu(scr)
            assert menu is not None
            assert menu._loading is False
            assert calls["n"] == 1
            assert ("Open" in menu._actions) or ("Resume" in menu._actions)

    asyncio.run(run())


def test_actions_worker_finishes_quietly_after_resume_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow menu probe may finish after Resume has detached the picker screen."""
    from worktree_manager.production_picker import project_config as _cfg
    from worktree_manager.production_picker import context as _context
    from worktree_manager.production_picker import engine_group_c as _engine_group_c

    src = _verb_fixture_source()
    wt_id = "anomalous-potato-win-20260627-stop"
    tdir = tmp_path / "worktrees"
    tdir.mkdir()
    (tdir / f"{wt_id}.yaml").write_text("id: x\n", encoding="utf-8")
    monkeypatch.setattr(_cfg, "tracking_dir", lambda project=None: tdir)
    monkeypatch.setattr(_context, "project", lambda: "example")
    gate = threading.Event()
    started = threading.Event()
    thread_errors: list[BaseException | None] = []
    original_excepthook = threading.excepthook

    def _gated_verify(
        project: str, *, worktree_ids: list[str] | None = None, timeout: float | None = None,
    ) -> types.SimpleNamespace:
        started.set()
        gate.wait()
        return types.SimpleNamespace(
            rows=[{
                "id": wt_id,
                "mux_session": False,
                "mux_attached": False,
                "mux_clients": 0,
                "session_lock_live": False,
            }],
            summary={},
        )

    def _capture_thread_error(args: threading.ExceptHookArgs) -> None:
        if args.thread is not None and args.thread.name == "pivot-action:Actions":
            thread_errors.append(args.exc_value)
            return
        original_excepthook(args)

    monkeypatch.setattr(_engine_group_c, "picker_reconcile_local", _gated_verify)
    monkeypatch.setattr(threading, "excepthook", _capture_thread_error)

    async def run() -> None:
        app = PickerApp(src, live=False)
        worker = None
        try:
            async with app.run_test(size=(118, 36)) as pilot:
                scr = app.query_one(PickerScreen)
                model = _section_model(scr)
                scr.machine_idx = model.local_index()
                scr.real_ops = True
                await pilot.pause()
                recs = model.list_records()
                stop_index = next(i for i, rec in enumerate(recs) if rec["id4"] == "stop")
                scr.data[stop_index]["raw"] = {"id": wt_id}
                scr.sel = ("L", stop_index)
                _section_actions(scr)._open_submenu()
                assert await asyncio.to_thread(started.wait, 1)
                worker = next(
                    thread for thread in scr._bg_threads
                    if thread.name == "pivot-action:Actions" and thread.is_alive())
                await pilot.pause()
                menu = _sub_menu(scr)
                assert menu is not None
                assert menu._actions[0] == "Resume"
                # The pending menu is intentionally inert; model an already
                # decided Resume exiting while its older probe is still held.
                app.result = {"action": "resume", "worktree_id": wt_id}
                app.exit()
                await pilot.pause()

            assert app.result["action"] == "resume"
        finally:
            gate.set()

        assert worker is not None
        await asyncio.to_thread(worker.join, 2)
        assert not worker.is_alive()
        assert thread_errors == []

    asyncio.run(run())


def test_registered_pivot_switch_pivot_cycles_left_rail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod

    d = tmp_path / "pivots"
    d.mkdir()
    _write_tasks_manifest(d)
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()
            # Profiles is under ⚙ Configuration and Maintenance is eliminated
            # (a hidden anchor, #1427), so only Worktrees + the registered pivot
            # ride the left rail.
            model = _section_model(scr)
            left = model._left_pivots()
            assert len(left) == 2
            kinds = []
            for _ in range(len(left)):
                kinds.append(model._kind())
                model._switch_pivot(1)
            assert kinds == ["worktrees", "registered"]
            assert scr.htab == 0                    # wrapped back to Worktrees
            # The left cycle never lands on the config-hosted or hidden pivots.
            seen = set()
            for _ in range(6):
                seen.add(model._kind())
                model._switch_pivot(1)
            assert "profiles" not in seen
            assert "maintenance" not in seen

    asyncio.run(run())


# --- cross-plugin worktree-row actions (#B) ---------------------------------

def test_worktree_action_matches_when_filter() -> None:
    """`when` gates a contributed worktree action to matching records."""
    from worktree_manager.production_picker.picker_tui import pivots

    def act(when: dict[str, object] | None) -> pivots.WorktreeAction:
        return pivots.WorktreeAction(key="k", label="L", run=("x",),
                                     source="s", when=when)

    assert pivots.worktree_action_matches(act(None), {"state": "ACTIVE"})
    assert pivots.worktree_action_matches(act({}), {"state": "ACTIVE"})
    assert pivots.worktree_action_matches(
        act({"state": ["ACTIVE", "WIP"]}), {"state": "WIP"})
    assert not pivots.worktree_action_matches(
        act({"state": ["ACTIVE"]}), {"state": "FINAL"})
    # boolean-ish match (JSON true vs Python bool)
    assert pivots.worktree_action_matches(act({"mux_live": True}),
                                          {"mux_live": True})
    assert not pivots.worktree_action_matches(act({"mux_live": True}),
                                              {"mux_live": False})


def _write_wt_actions(directory: Path, actions: list[dict[str, object]]) -> None:
    import json
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "bridge.json").write_text(
        json.dumps({"worktree_actions": actions}), encoding="utf-8")


def test_contributed_worktree_action_in_submenu_and_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manifest with only `worktree_actions` (no list pivot) augments a
    worktree's Enter sub-menu; `when` filters; Enter runs it with a substituted
    context and never shadows a built-in verb (#B)."""
    from typing import TypedDict

    from worktree_manager.production_picker.picker_tui import tasks
    from worktree_manager.production_picker.picker_tui.pivot_actions import WorktreeAction

    pv = tmp_path / "pivots"
    _write_wt_actions(pv, [
        {"label": "Send message", "run": [sys.executable, "send", "{worktree}",
                                          "--machine", "{machine}"]},
        {"label": "Only when final", "run": [sys.executable],
         "when": {"state": "FINAL"}},
    ])
    monkeypatch.setenv("AGENT_WORKTREES_PIVOTS_DIR", str(pv))
    monkeypatch.setenv("AGENT_WORKTREES_PLUGINS_DIR", str(tmp_path / "plugins"))
    (tmp_path / "plugins").mkdir()

    class _Capture(TypedDict, total=False):
        label: str
        ctx: dict[str, object]

    captured: _Capture = {}

    def fake_run(action: WorktreeAction, ctx: Mapping[str, object]) -> tuple[bool, str]:
        captured["label"] = action.label
        captured["ctx"] = dict(ctx)
        return (True, "sent")

    monkeypatch.setattr(tasks, "run_worktree_action", fake_run)

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()
            assert scr.wt_actions, "worktree actions discovered"

            # Focus a non-final worktree row and open its sub-menu.
            row = next(i for i, r in enumerate(model.list_records())
                       if r["state"] != "FINAL")
            scr.sel = ("L", row)
            _section_actions(scr)._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            acts = menu._actions
            assert "Send message" in acts             # unconditional action
            assert "Only when final" not in acts       # gated out by `when`
            send = next(a for a in scr.wt_actions if a.label == "Send message")
            assert send.source == "bridge"

            # Enter runs it with a substituted worktree context.
            for _ in range(acts.index("Send message")):
                await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()
            assert not _sub_menu_open(scr)
            assert captured["label"] == "Send message"
            assert captured["ctx"]["worktree"]         # the worktree id
            assert captured["ctx"]["machine"]

    asyncio.run(run())


def _write_config_sections(directory: Path, sections: list[dict[str, object]]) -> None:
    import json
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "net.json").write_text(
        json.dumps({"config_sections": sections}), encoding="utf-8")


def test_contributed_config_section_in_cfgmenu_and_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manifest with only `config_sections` (no list pivot) augments the ⚙
    Configuration menu after built-in Profiles; Enter runs it with a substituted
    context and never displaces Profiles (#B slice 2)."""
    from typing import TypedDict

    from worktree_manager.production_picker.picker_tui import tasks
    from worktree_manager.production_picker.picker_tui.pivot_actions import ConfigSection

    pv = tmp_path / "pivots"
    _write_config_sections(pv, [
        {"label": "SSH",
         "run": [sys.executable, "config", "--machine", "{machine}"]},
        {"label": "MCP", "run": [sys.executable, "menu"]},
    ])
    monkeypatch.setenv("AGENT_WORKTREES_PIVOTS_DIR", str(pv))
    monkeypatch.setenv("AGENT_WORKTREES_PLUGINS_DIR", str(tmp_path / "plugins"))
    (tmp_path / "plugins").mkdir()

    class _Capture(TypedDict, total=False):
        label: str
        source: str
        ctx: dict[str, object]

    captured: _Capture = {}

    def fake_run(section: ConfigSection, ctx: Mapping[str, object]) -> tuple[bool, str]:
        captured["label"] = section.label
        captured["source"] = section.source
        captured["ctx"] = dict(ctx)
        return (True, "opened")

    monkeypatch.setattr(tasks, "run_config_section", fake_run)

    src = _profiles_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            actions = _section_actions(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()
            assert scr.config_sections, "config sections discovered"

            scr.sel = ("CFG", 0)
            actions._activate()
            await pilot.pause()
            assert not _cfg_menu_open(scr)
            labels = [scr.htabs[index] for index in model._config_pivots()]
            assert labels[0] == "Profiles"
            assert labels[1:] == ["SSH", "MCP", "Installation & Updates", "Authentication"]

            await pilot.press("right")
            await pilot.pause()
            assert model._kind() == "config_section"
            assert not captured             # browsing a one-shot section is inert
            actions._activate_config_section()
            for _ in range(50):
                await pilot.pause()
                if captured:
                    break
            assert captured["label"] == "SSH"
            assert captured["source"] == "net"
            assert "machine" in captured["ctx"]

            scr.sel = ("M", 0)
            await pilot.press("left")
            await pilot.pause()
            assert not _cfg_menu_open(scr)
            assert model._kind() == "profiles"

    asyncio.run(run())


def test_contributed_config_section_confirm_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A contributed config section's `confirm: true` (#6044) gates its run
    behind an ActionConfirmScreen are-you-sure -- Cancel leaves it unrun,
    Confirm runs it."""

    from worktree_manager.production_picker.picker_tui import tasks
    from worktree_manager.production_picker.picker_tui.engine import (
        ActionConfirmScreen,
        FocusGroup,
    )
    from worktree_manager.production_picker.picker_tui.pivot_actions import ConfigSection

    pv = tmp_path / "pivots"
    _write_config_sections(pv, [
        {"label": "SSH", "run": [sys.executable, "config"], "confirm": True},
    ])
    monkeypatch.setenv("AGENT_WORKTREES_PIVOTS_DIR", str(pv))
    monkeypatch.setenv("AGENT_WORKTREES_PLUGINS_DIR", str(tmp_path / "plugins"))
    (tmp_path / "plugins").mkdir()

    ran: list[str] = []

    def run_section(section: ConfigSection, ctx: Mapping[str, object]) -> tuple[bool, str]:
        ran.append(section.label)
        return (True, "opened")

    monkeypatch.setattr(tasks, "run_config_section", run_section)

    src = _profiles_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            actions = _section_actions(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()

            scr.sel = ("CFG", 0)
            actions._activate()
            await pilot.pause()
            while scr.htabs[scr.htab] != "SSH":
                model._rotate_machine(1)
                await pilot.pause()
            actions._activate_config_section()
            await _wait_for_confirm_screen(app, pilot)
            # confirm:true -- SSH must NOT have run yet; the cfg menu is gone,
            # replaced by the confirm gate.
            assert not _cfg_menu_open(scr)
            assert isinstance(app.screen, ActionConfirmScreen)
            assert ran == []

            # Cancel (the initial choice) leaves it unrun.
            group = app.screen.query_one(FocusGroup)
            assert group.value == "cancel"
            await pilot.press("enter")
            await pilot.pause()
            assert not isinstance(app.screen, ActionConfirmScreen)
            assert ran == []

            # This time confirm the section's explicit action.
            actions._activate_config_section()
            await _wait_for_confirm_screen(app, pilot)
            assert isinstance(app.screen, ActionConfirmScreen)
            await pilot.press("left")        # Cancel -> Confirm
            await pilot.press("enter")
            await pilot.pause()
            assert not isinstance(app.screen, ActionConfirmScreen)
            assert ran == ["SSH"]

    asyncio.run(run())


def test_contributed_worktree_action_confirm_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A contributed worktree action's `confirm: true` (#6044) gates its run
    behind an ActionConfirmScreen are-you-sure -- Cancel leaves it unrun,
    Confirm runs it."""

    from worktree_manager.production_picker.picker_tui import tasks
    from worktree_manager.production_picker.picker_tui.engine import (
        ActionConfirmScreen,
        FocusGroup,
    )
    from worktree_manager.production_picker.picker_tui.pivot_actions import WorktreeAction

    pv = tmp_path / "pivots"
    _write_wt_actions(pv, [
        {"label": "Send message", "run": [sys.executable, "send"],
         "confirm": True},
    ])
    monkeypatch.setenv("AGENT_WORKTREES_PIVOTS_DIR", str(pv))
    monkeypatch.setenv("AGENT_WORKTREES_PLUGINS_DIR", str(tmp_path / "plugins"))
    (tmp_path / "plugins").mkdir()

    ran: list[str] = []

    def run_action(action: WorktreeAction, ctx: Mapping[str, object]) -> tuple[bool, str]:
        ran.append(action.label)
        return (True, "sent")

    monkeypatch.setattr(tasks, "run_worktree_action", run_action)

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()
            assert scr.wt_actions

            row = next(i for i, r in enumerate(model.list_records())
                       if r["state"] != "FINAL")
            scr.sel = ("L", row)
            _section_actions(scr)._open_submenu()
            await pilot.pause()
            menu = _sub_menu(scr)
            assert menu is not None
            acts = menu._actions
            for _ in range(acts.index("Send message")):
                await pilot.press("down")
            await pilot.press("enter")
            await _wait_for_confirm_screen(app, pilot)
            assert not _sub_menu_open(scr)
            assert isinstance(app.screen, ActionConfirmScreen)
            assert ran == []

            group = app.screen.query_one(FocusGroup)
            assert group.value == "cancel"   # Cancel is the initial choice
            await pilot.press("left")        # Cancel -> Confirm
            await pilot.press("enter")
            await pilot.pause()
            assert not isinstance(app.screen, ActionConfirmScreen)
            assert ran == ["Send message"]

    asyncio.run(run())


@pytest.mark.guard
def test_palette_no_stray_shade_literals() -> None:
    """Item E guardrail (#85): the render methods route de-emphasized text
    through the named ``C_*`` palette, not bare shade codes. Assert no routed
    shade literal survives inside a ``style=`` context outside the palette
    definitions, so the semantic-visual-language stays coherent and new stray
    literals can't silently creep back in."""
    from pathlib import Path

    from worktree_manager.production_picker.picker_tui import engine

    routed = ("grey70", "grey78", "grey62", "grey54")
    offenders = []
    for i, ln in enumerate(
        Path(engine.__file__).read_text(encoding="utf-8").splitlines(), 1
    ):
        if ln.lstrip().startswith("C_"):   # palette defs may name the raw shade
            continue
        if "style=" in ln and any(
            f'"{s}"' in ln or f"'{s}'" in ln for s in routed
        ):
            offenders.append((i, ln.strip()))
    assert not offenders, f"stray shade literals in style= contexts: {offenders}"


@pytest.mark.guard
def test_manual_overlay_seam_is_retired() -> None:
    """Item F1 (#85) consolidated the modal overlays into one registry so
    dispatch + render shared a single source of truth; F4 then migrated every
    overlay to a native Textual ``ModalScreen`` and (this slice) **retired the
    now-empty seam**. Assert (a) the seam methods are gone -- ``_overlay_registry``
    / ``_active_overlay`` no longer exist on ``PickerScreen``; (b) a nav key
    drives the main-view selection (nothing intercepts it -- Textual's screen
    stack owns every modal now). (That a global BINDING key still bubbles, and is
    correctly swallowed while a modal is up, is covered by the F3 keyboard
    guards.)"""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            await pilot.pause()

            # (a) The manual seam is gone -- no vestigial registry/active-overlay.
            assert not hasattr(scr, "_overlay_registry")
            assert not hasattr(scr, "_active_overlay")

            # (b) A nav key drives the main-view selection directly.
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()
            assert model.list_records()
            assert isinstance(scr.wt_sel, ListSelection)
            scr.wt_sel.clear()
            scr.sel = ("L", 0)
            stops = model.stops()
            assert ("L", 0) in stops
            idx = stops.index(("L", 0))
            scr._dispatch_key("down")
            assert scr.sel == stops[min(idx + 1, len(stops) - 1)]  # main nav moved

    asyncio.run(run())


@pytest.mark.guard
def test_canonical_key_folds_framework_aliases() -> None:
    """Item F2 (#88): framework key-name aliases fold to one canonical token;
    unaliased keys pass through unchanged."""
    from worktree_manager.production_picker.picker_tui.engine import canonical_key as legacy_canonical_key

    canonical_key = cast(Callable[[str], str], legacy_canonical_key)

    assert canonical_key("left_square_bracket") == "["
    assert canonical_key("right_square_bracket") == "]"
    assert canonical_key("ctrl+at") == "ctrl+space"      # Ctrl+Space == NUL
    for k in ("down", "up", "enter", "escape", "tab", "ctrl+left", "[", "]",
              "space", "ctrl+space", "shift+tab", "q"):
        assert canonical_key(k) == k


def test_ctrl_space_alias_toggles_like_space() -> None:
    """_dispatch_key canonicalizes 'ctrl+at' up front, so Ctrl+Space toggles a
    worktree row exactly as Space does -- proving the fold reaches downstream
    matching (#88 F2)."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()
            assert model._kind() == "worktrees" and model.list_records()
            selection = scr.wt_sel
            assert isinstance(selection, ListSelection)
            selection.clear()
            scr.sel = ("L", 0)
            assert len(selection) == 0
            scr._dispatch_key("ctrl+at")            # the framework alias for C-Space
            assert len(selection) == 1          # toggled the row ON like Space
            scr._dispatch_key("ctrl+space")         # the canonical name
            assert len(selection) == 0          # toggled it back OFF

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Real-framework keyboard integration (pilot.press) -- the F3/F4 safety net.
#
# Unlike the tests above (which call scr._dispatch_key(...) directly), these drive
# keys through Textual's ACTUAL input pipeline: pilot.press -> Key event ->
# PickerScreen.on_key (event.stop / prevent_default) -> handle_key. They lock the
# current keyboard behavior through the real dispatch so the native-focus rewires
# (moving global keys to Textual BINDINGS in F3, overlays to ModalScreen in F4)
# can be validated against genuine key events, not a bypass (#88).
#
# Focus barrier (#4217): the picker arms its initial region focus via
# ``call_after_refresh(_nf_initial_focus)`` -- so ``_nf_mounted`` flips (and the
# native data list gains focus) only AFTER a refresh, not synchronously on mount.
# A single ``pilot.pause()`` is not a reliable barrier for that deferred focus:
# under cross-module timing (the full suite) ``pilot.press`` could fire before
# the target region widget is focused and the key would be dropped -- so these
# tests failed only in cross-module runs, never in isolation. ``_nf_settle``
# pumps refreshes until the NF focus is armed, then mirrors framework focus onto
# the current ``sel`` so the key routes to the right region widget deterministically.
# ---------------------------------------------------------------------------

async def _nf_settle(pilot: Pilot[object], scr: PickerScreen) -> None:
    """Deterministic focus/mount barrier before driving real key events (#4217).

    Wait (bounded) for the deferred ``_nf_initial_focus`` to arm ``_nf_mounted``,
    then sync the framework focus to the test's target ``sel`` so ``pilot.press``
    reaches the intended region widget regardless of cross-module timing. Call it
    AFTER setting the target ``sel`` and BEFORE the first ``pilot.press``."""
    for _ in range(20):
        if getattr(scr, "_nf_mounted", False):
            break
        await pilot.pause()
    scr._sync_focus_to_sel()
    await pilot.pause()


def test_kbd_real_pipeline_space_toggles_row() -> None:
    """Space through the real pipeline toggles the focused worktree row."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()
            assert model._kind() == "worktrees" and model.list_records()
            selection = scr.wt_sel
            assert isinstance(selection, ListSelection)
            selection.clear()
            scr.sel = ("L", 0)
            await _nf_settle(pilot, scr)
            await pilot.press("space")
            await pilot.pause()
            assert len(selection) == 1          # real event toggled it ON
            await pilot.press("space")
            await pilot.pause()
            assert len(selection) == 0          # and back OFF

    asyncio.run(run())


def test_kbd_real_pipeline_down_up_moves_within_list() -> None:
    """↓/↑ through the real pipeline move the focus index within the list."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()
            if len(model.list_records()) < 2:
                return
            scr.sel = ("L", 0)
            await _nf_settle(pilot, scr)
            await pilot.press("down")
            await pilot.pause()
            assert scr.sel == ("L", 1)
            await pilot.press("up")
            await pilot.pause()
            assert scr.sel == ("L", 0)

    asyncio.run(run())


def test_kbd_real_pipeline_bracket_pivot_roundtrip() -> None:
    """The pivot-rotate shortcut (]/[) survives the real pipeline (incl. the
    left_square_bracket/right_square_bracket framework aliases) and round-trips
    back to the starting pivot."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            await pilot.pause()
            start = scr.htab
            await _nf_settle(pilot, scr)
            await pilot.press("]")
            await pilot.pause()
            await pilot.press("[")
            await pilot.pause()
            assert scr.htab == start             # rotate there and back

    asyncio.run(run())


def test_kbd_real_pipeline_enter_opens_submenu_escape_closes() -> None:
    """Enter on a worktree row opens its overlay and Escape closes it -- proving
    the modal overlay captures REAL key events end-to-end (the property F4's
    ModalScreen conversion must preserve)."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()
            assert model.list_records()
            assert isinstance(scr.wt_sel, ListSelection)
            scr.wt_sel.clear()
            scr.sel = ("L", 0)
            await _nf_settle(pilot, scr)
            await pilot.press("enter")
            await pilot.pause()
            assert _sub_menu_open(scr)            # modal opened via real event
            await pilot.press("escape")
            await pilot.pause()
            assert not _sub_menu_open(scr)        # and closed via real event

    asyncio.run(run())


def test_kbd_real_pipeline_escape_opens_quit_confirm_and_n_cancels() -> None:
    """With nothing to collapse, Escape through the real pipeline pushes the
    quit-confirm ModalScreen (F4); 'n' dismisses it -- the top-level guard
    against an accidental exit, validated end-to-end through Textual's screen
    stack."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            await pilot.pause()
            assert isinstance(scr.wt_sel, ListSelection)
            scr.wt_sel.clear()
            scr.sel = ("BTN", 0)
            await _nf_settle(pilot, scr)
            await pilot.press("escape")
            await pilot.pause()
            assert _quit_modal_open(scr)          # modal pushed via real event
            await pilot.press("n")
            await pilot.pause()
            assert not _quit_modal_open(scr)      # and dismissed

    asyncio.run(run())


@pytest.mark.guard
def test_kbd_real_pipeline_ctrl_shift_rotates_pivot_via_binding() -> None:
    """Ctrl+Shift+←/→ is owned by Textual BINDINGS (F3), no longer the manual
    dispatcher. Driven through the real pipeline it must still rotate the pivot
    (and round-trip) -- proving the binding action fires end-to-end (#88)."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()
            if len(model._left_pivots()) < 2:
                return                            # nothing to rotate between
            start = scr.htab
            await _nf_settle(pilot, scr)
            await pilot.press("ctrl+shift+right")
            await pilot.pause()
            assert scr.htab != start              # the binding action fired
            await pilot.press("ctrl+shift+left")
            await pilot.pause()
            assert scr.htab == start              # and rotates back

    asyncio.run(run())


@pytest.mark.guard
def test_kbd_real_pipeline_binding_gated_by_overlay() -> None:
    """A global binding must NOT fire while a modal overlay owns the keyboard.
    With the per-worktree action menu (a native ModalScreen, #88 F4) on the
    screen stack, *it* -- not the base PickerScreen -- is the active screen, so
    Ctrl+Shift+→ reaches the modal (which ignores it) and never fires the base
    screen's pivot-rotate BINDING. The pivot stays put -- the overlay-precedence
    invariant, now enforced by Textual's own screen stack rather than the manual
    dispatcher."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()
            if len(model._left_pivots()) < 2 or not model.list_records():
                return
            assert isinstance(scr.wt_sel, ListSelection)
            scr.wt_sel.clear()
            scr.sel = ("L", 0)
            await _nf_settle(pilot, scr)
            await pilot.press("enter")            # open the worktree overlay (modal)
            await pilot.pause()
            assert _sub_menu_open(scr)
            htab_before = scr.htab
            await pilot.press("ctrl+shift+right")  # must be swallowed, not rotate
            await pilot.pause()
            assert _sub_menu_open(scr)             # overlay still up
            assert scr.htab == htab_before         # pivot NOT rotated
            await pilot.press("escape")
            await pilot.pause()
            assert not _sub_menu_open(scr)

    asyncio.run(run())




def test_msgview_overlay_lists_full_session_ids_and_titles() -> None:
    """The recent-messages overlay lists each session's FULL id + title so the
    operator can copy an id out (terminal selection) for a manual
    ``copilot --resume <id>`` (session-lifecycle diagnostic legibility). The
    head session is marked current; the id is not truncated."""
    src = _fixture_source()
    full_head = "11111111-2222-3333-4444-555555555555"
    full_old = "66666666-7777-8888-9999-000000000000"

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            await pilot.pause()
            rec = {"raw": {"id": "anomalous-potato-win-20260627-aaaa"},
                   "machine": "anomalous-potato", "env": "Win",
                   "id4": "aaaa", "title": "Fix the thing", "state": "wip"}
            scr.msgview = {
                "rec": rec, "limit": 3, "loading": False, "error": None,
                "session_id": full_head, "scroll": 0,
                "messages": [{"role": "user", "text": "hello"}],
                "sessions": [
                    {"id": full_head, "name": "Current work",
                     "is_head": True, "state": "active"},
                    {"id": full_old, "name": "Earlier work",
                     "is_head": False, "state": "handed-off"},
                ],
            }
            # The viewer is a native MsgViewScreen now (#88 F4): its panel
            # renders the engine-owned msgview state. Inspect the panel text
            # directly (PickerScreen.render no longer draws the overlay).
            from rich.text import Text

            renderable = MsgViewScreen(scr)._panel().renderable
            assert isinstance(renderable, Text)
            out = renderable.plain
            # Full ids are present (untruncated) for terminal copy.
            assert full_head in out
            assert full_old in out
            # Titles are shown.
            assert "Current work" in out
            assert "Earlier work" in out
            # The head is marked current; a concluded one shows its state.
            assert "current" in out
            assert "handed-off" in out

    asyncio.run(run())


def test_global_binding_keys_bubble_without_crashing() -> None:
    """Regression: the manual key dispatcher must NOT be named ``handle_key``
    -- that shadows Textual's ``Widget.handle_key`` coroutine, which ``_on_key``
    awaits to run the BINDINGS system. When a global BINDING key (Ctrl+←/→,
    F3/F4/F5) bubbles to the framework with no overlay active, awaiting the old
    synchronous override returned ``None`` and crashed
    ("object NoneType can't be used in 'await' expression"). Pressing them via
    the real key pipeline must dispatch cleanly."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            await pilot.pause()
            # These route through Textual's native binding dispatch (the path
            # that crashed). None may raise.
            for key in ("ctrl+right", "ctrl+left",
                        "ctrl+shift+right", "ctrl+shift+left"):
                await pilot.press(key)
                await pilot.pause()
            # The app survived (no exception captured by the test harness).
            assert app.query_one(PickerScreen) is scr

    asyncio.run(run())


def test_tick_services_deferred_nav_refresh() -> None:
    """Held-arrow flood guard (dotfiles#948 follow-up): a cursor move marks the
    chrome dirty (``_nav_dirty``) instead of refreshing synchronously per key;
    the render tick coalesces it into a single refresh (and clears the flag), so
    key-repeat can never flood the SSH/tmux link with full-screen repaints."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            await pilot.pause()
            scr._nav_dirty = True
            calls: list[int] = []
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(scr, "refresh", lambda *a, **k: calls.append(1))
                scr._tick()
            assert calls, "tick did not service the deferred nav refresh"
            assert scr._nav_dirty is False

    asyncio.run(run())


def test_submit_error_screen_survives_a_bracketed_error_detail() -> None:
    """A live crash (operator report, 2026-10-05): ``SubmitErrorScreen`` used
    to pass its raw ``detail`` string straight to ``Static()``, whose default
    ``markup=True`` parses it as Rich/Textual markup. A submission failure's
    own detail text is arbitrary command output or an exception's own
    ``str()`` -- commonly containing a stray/mismatched bracket a real
    operator can't control (a URL path segment, a regex character class, a
    Windows error annotation). A markup-looking fragment with no valid match
    (confirmed reproducing: a stray closing tag like ``[/]``) crashes the
    WHOLE app via ``MarkupError`` the moment the compositor lays out this
    screen -- this IS the error-reporting surface itself, so there is no
    further fallback once it crashes, turning a recoverable submission
    failure into a hard crash. The detail must render as literal text
    regardless of its content."""
    from worktree_manager.production_picker.picker_tui.engine import SubmitErrorScreen

    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            await pilot.pause()
            await app.push_screen(
                SubmitErrorScreen(
                    "Steer",
                    "command failed: unexpected token near path/[/]/segment",
                    Path("C:/Users/operator/.worktree-manager/steer-drafts/wt-one.json"),
                )
            )
            # The exact crash site: compositor layout/reflow of the pushed
            # screen -- a real pilot.pause() actually exercises it, not just
            # construction/compose().
            await pilot.pause()
            assert any(isinstance(s, SubmitErrorScreen) for s in app.screen_stack), (
                "SubmitErrorScreen did not survive mounting a bracketed detail")

    asyncio.run(run())


def _track_section_refreshes(
    screen: PickerScreen, segments: tuple[str, ...], touched: set[str], patch: pytest.MonkeyPatch,
) -> None:
    from typing import TypeVar

    from textual.widget import Widget

    _Result = TypeVar("_Result")

    def track(
        segment: str, original: Callable[_RunTestParams, _Result],
    ) -> Callable[_RunTestParams, _Result]:
        def tracked(*args: _RunTestParams.args, **kwargs: _RunTestParams.kwargs) -> _Result:
            touched.add(segment)
            return original(*args, **kwargs)

        return tracked

    for segment in segments:
        if segment == "nf-body-data":
            data = screen.query_one(f"#{segment}", _PickerNativeData)
            patch.setattr(data, "refresh_data", track(segment, data.refresh_data))
        else:
            widget = screen.query_one(f"#{segment}", Widget)
            patch.setattr(widget, "refresh", track(segment, widget.refresh))


def test_tick_pure_cosmetic_pulse_narrows_segment_refresh_to_chrome_and_body() -> None:
    """pivot-streaming-transport Phase 4: a cosmetic-only idle tick (no busy
    state, no pending nav -- the ``frame % 5 == 0`` branch firing alone) must
    refresh ONLY the two segments that can actually depend on the clock-driven
    pulse (``nf-chrome``'s pulsing status dot, ``nf-body-data``'s own internal
    pulse fast-path, #4719) -- never the other five (title/pivots/machine/
    buttons/footer), which have no pulse/spin dependency when nothing else is
    busy. A competing busy condition must still refresh every segment,
    unchanged from before Phase 4."""
    src = _fixture_source()
    all_segments = ("nf-title", "nf-pivots", "nf-chrome", "nf-machine",
                     "nf-buttons", "nf-body-data", "nf-footer")

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            scr.machine_idx = _section_model(scr).local_index()
            await pilot.pause()

            touched: set[str] = set()
            patch = pytest.MonkeyPatch()
            try:
                _track_section_refreshes(scr, all_segments, touched, patch)
                # Pure cosmetic pulse: no busy condition, no pending nav, only
                # the periodic frame%5==0 branch can fire.
                scr._busy_label = None
                scr._nav_dirty = False
                scr.frame = 4  # next _tick() increments to 5 -> frame % 5 == 0
                touched.clear()
                scr._tick()
                assert touched == {"nf-chrome", "nf-body-data"}, (
                    f"pure pulse tick touched unexpected segments: {touched}")

                # A competing busy condition must still refresh every segment
                # -- the narrowing never applies when anything else (busy)
                # triggered the tick's refresh too.
                scr._busy_label = "doing a thing"
                scr._nav_dirty = False
                scr.frame = 9
                touched.clear()
                scr._tick()
                assert touched == set(all_segments), (
                    f"busy-driven tick unexpectedly narrowed segments: {touched}")
            finally:
                scr._busy_label = None
                patch.undo()

    asyncio.run(run())


def test_tick_narrowed_cause_never_marks_the_whole_screen_region_dirty() -> None:
    """pivot-streaming-transport Phase 4 (correction over #5418/#5433):
    narrowing WHICH child segment widgets get refreshed is, on its own,
    provably unable to change Textual's full-vs-incremental compositor
    choice -- ``Widget.refresh()`` called with no explicit regions marks the
    CALLING widget's own entire area dirty (``Widget._set_dirty()``), and
    the calling widget for a bare ``self.refresh(cause=...)`` is the SCREEN
    itself. ``_compositor.render_update()`` chooses ``render_full_update()``
    specifically when the screen's own full region is in its dirty set, so a
    screen-level refresh call alone already forces a full repaint regardless
    of which children were also touched. This test proves the actual fix:
    for an audited narrowed cause, the screen's own full region is NEVER
    added to its dirty set -- only a busy/unaudited (``cause=None``) refresh
    adds it, exactly like before Phase 4."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()
            full_region = scr.outer_size.region

            # Pure cosmetic pulse (narrowed): the screen's own region must
            # NEVER be added to its dirty set.
            scr._dirty_regions.clear()
            scr._busy_label = None
            scr._nav_dirty = False
            scr.frame = 4
            scr._tick()
            assert full_region not in scr._dirty_regions, (
                "a narrowed pulse tick marked the whole screen region dirty "
                "-- this defeats the entire Phase 4 narrowing (Textual's "
                "render_update() would still choose a full repaint)")

            # Pure nav (narrowed): same guarantee.
            scr._dirty_regions.clear()
            scr.sel = ("L", 1)
            model._wt_track_focus()
            scr._nav_dirty = True
            scr.frame = 1
            scr._tick()
            assert full_region not in scr._dirty_regions, (
                "a narrowed nav tick marked the whole screen region dirty")

            # A competing busy condition (unnarrowed, cause=None) MUST still
            # mark the whole screen dirty -- this guarantee only narrows
            # audited causes, never the general case.
            scr._dirty_regions.clear()
            scr._busy_label = "doing a thing"
            scr._nav_dirty = False
            scr.frame = 2
            scr._tick()
            assert full_region in scr._dirty_regions, (
                "a busy (unnarrowed) tick failed to mark the whole screen "
                "dirty -- this would be an unrelated regression in the "
                "ordinary, non-narrowed refresh path")

    asyncio.run(run())


def test_native_data_content_repaint_patches_one_row_without_a_full_rebuild() -> None:
    """pivot-streaming-transport Phase 4: a background reconcile that changes
    one row's ``sess`` (LIVE column -- e.g. a mux attachment landing
    asynchronously, same id order, same state) must patch just that row via
    ``replace_option_prompt_at_index`` -- never a full ``_rebuild()``
    clear+reconstruct -- and the patched text must actually reflect the new
    value. A companion state-changing edit (which can move a row to a
    different section) must still fall back to a full rebuild -- the safety
    guard `_try_content_repaint` exists to enforce."""
    import datetime
    import types

    from textual.visual import VisualType

    from worktree_manager.production_picker.picker_tui import derive
    from worktree_manager.production_picker.picker_tui.deferred_row import DeferredRow

    def _multi_row_src() -> types.SimpleNamespace:
        derive.NOW = datetime.datetime(2026, 6, 27, 18, 0, 0)
        local = ("anomalous-potato", "Win")
        raws = [
            {"id": f"anomalous-potato-win-20260627-{i:04d}",
             "title": f"Row {i}", "status": "active",
             "started_at": "2026-06-27T17:00:00", "turn_count": i,
             "state": "wip"}
            for i in range(5)
        ]
        s = types.SimpleNamespace()
        s.LOCAL = local
        s.LOCAL_LABEL = "lc"
        s.machines = lambda: [("anomalous-potato Win", "anomalous-potato", "Win", True)]
        s.bucket = derive.bucket
        s.for_machine = derive.for_machine
        s.load = lambda: [derive.norm(w, *local) for w in raws]
        return s

    async def run() -> None:
        src = _multi_row_src()
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()
            nl = scr.query_one("#nf-body-data", _PickerNativeData)

            rebuild_calls: list[int] = []
            original_rebuild = nl._rebuild

            def _tracked_rebuild() -> None:
                rebuild_calls.append(1)
                original_rebuild()

            patch_calls: list[int] = []
            original_patch = nl.replace_option_prompt_at_index

            def _tracked_patch(index: int, prompt: VisualType) -> _PickerNativeData:
                patch_calls.append(index)
                return original_patch(index, prompt)

            object.__setattr__(nl, "_rebuild", _tracked_rebuild)
            object.__setattr__(nl, "replace_option_prompt_at_index", _tracked_patch)
            try:
                # Capture row 2's key BEFORE mutating it, from the current,
                # already-rendered data (not a post-hoc search by new value).
                row2_before = next(r for r in model.list_records()
                                    if r.get("id4", "").endswith("0002"))
                rid2 = model._row_key(row2_before)
                assert rid2 is not None
                idx2_before = nl._l_rows[rid2][0]
                before_prompt = nl.get_option_at_index(idx2_before).prompt
                assert isinstance(before_prompt, DeferredRow)
                assert "-" in before_prompt.plain

                # Content-only change: row 2's mux attachment lands
                # asynchronously (sess flips "-" -> "MUX(1)"), state
                # untouched. Mutate the screen's own already-normalized
                # ``scr.data`` directly (the real path a background
                # reconcile/poll actually uses, e.g. `_apply_loader_records()`
                # / `self.data[i] = row`), not the raw source -- `live=False`
                # never re-invokes `src.load()` on its own.
                row2_live = next(w for w in scr.data
                                  if model._row_key(w) == rid2)
                row2_live["mux_session"] = True
                row2_live["mux_attached"] = True
                row2_live["mux_clients"] = 1
                row2_live["sess"] = "MUX(1)"
                rebuild_calls.clear()
                patch_calls.clear()
                nl.refresh_data()
                assert not rebuild_calls, (
                    "a content-only sess change triggered a full _rebuild() "
                    "-- the content-repaint fast path should have handled it")
                assert patch_calls == [idx2_before, idx2_before + 1], (
                    f"expected title/detail patches at index {idx2_before}, "
                    f"got {patch_calls}")
                idx2 = nl._l_rows[rid2][0]
                prompt = nl.get_option_at_index(idx2).prompt
                assert isinstance(prompt, DeferredRow)
                assert "MUX(1)" in prompt.plain, (
                    "the patched row's displayed text doesn't reflect the "
                    "new sess value -- the content-repaint fast path ran "
                    "but didn't actually update what's on screen")

                # A STATE change (not just content) must NOT take this fast
                # path -- it can move the row to a different section.
                row3_live = next(w for w in scr.data
                                  if (w.get("id4") or "").endswith("0003"))
                row3_live["state"] = "unused"
                rebuild_calls.clear()
                nl.refresh_data()
                assert rebuild_calls, (
                    "a state change incorrectly took the content-repaint "
                    "fast path instead of falling back to a full rebuild")
            finally:
                object.__setattr__(nl, "_rebuild", original_rebuild)
                object.__setattr__(nl, "replace_option_prompt_at_index",
                                   original_patch)

    asyncio.run(run())


def test_tick_pure_nav_narrows_segment_refresh_to_body_and_footer() -> None:
    """pivot-streaming-transport Phase 4: a pure in-list nav tick (``_nav_
    dirty`` set, no busy condition) must refresh ONLY ``nf-body-data`` and
    ``nf-footer`` -- the two segments empirically confirmed (a headless
    harness diffing each segment's actual rendered content across a real nav
    move, including the one-time ``wt_sel`` 0->1 boot-edge-case from
    ``_wt_track_focus()``'s "selection follows focus" rule, #2258 P3-1) to
    ever depend on ``sel`` moving within the Worktrees list body.
    ``nf-title``/``nf-pivots``/``nf-chrome``/``nf-machine``/``nf-buttons``
    never change for an in-list move (``build_chrome()``'s own ``sel``
    checks only compare against the ``"M"``/``"BTN"`` zones, never an
    in-zone index). ``nf-body-sticky`` was never part of this method's
    refresh set in the first place (it manages its own repaint via
    ``set_lines()``'s own content-equality check, called separately) -- not
    narrowed away, correctly absent both before and after this change. A
    competing busy condition must still refresh every segment."""
    src = _fixture_source()
    all_segments = ("nf-title", "nf-pivots", "nf-chrome", "nf-machine",
                     "nf-buttons", "nf-body-data", "nf-footer")

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            await pilot.pause()

            touched: set[str] = set()
            patch = pytest.MonkeyPatch()
            try:
                _track_section_refreshes(scr, all_segments, touched, patch)
                # Pure nav: a real in-list cursor move (through the actual
                # production call path, not a hand-set flag) sets
                # `_nav_dirty`; no busy condition. No `await` happens between
                # patching and this synchronous `_tick()` call, so the real
                # background render timer (which also drives `_tick()` on its
                # own schedule) cannot interleave -- asyncio only switches
                # tasks at an await point.
                scr._busy_label = None
                scr.sel = ("L", 1)
                model._wt_track_focus()
                scr._nav_dirty = True
                scr.frame = 1  # not a multiple of 5 -- isolates the nav path
                touched.clear()
                scr._tick()
                assert touched == {"nf-body-data", "nf-footer"}, (
                    f"pure nav tick touched unexpected segments: {touched}")

                # A second, steady-state nav move (wt_sel already tracks
                # focus from the move above) narrows identically.
                scr.sel = ("L", 2)
                model._wt_track_focus()
                scr._nav_dirty = True
                scr.frame = 2
                touched.clear()
                scr._tick()
                assert touched == {"nf-body-data", "nf-footer"}, (
                    f"steady-state nav tick touched unexpected segments: {touched}")

                # A competing busy condition must still refresh every segment.
                scr._busy_label = "doing a thing"
                scr._nav_dirty = True
                scr.frame = 3
                touched.clear()
                scr._tick()
                assert touched == set(all_segments), (
                    f"busy+nav tick unexpectedly narrowed segments: {touched}")
            finally:
                scr._busy_label = None
                patch.undo()

    asyncio.run(run())


def test_registered_pivot_grouped_columns_and_task_correlation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grouped, account-scoped columns pivot: rows render under a
    section header, and the claiming worktree id is correlated to the owning
    worktree's title (the TASK column) via the Picker's worktree records."""
    import json as _json

    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod

    d = tmp_path / "pivots"
    d.mkdir()
    manifest = {
        "label": "CodeSpaces",
        "after": "Worktrees",
        "scope": "account",
        "list": [sys.executable],
        "entry": {"id": "id", "title": "display", "worktree": "worktree",
                  "group": "group"},
        "columns": [
            {"key": "display", "header": "codespace", "width": 22},
            {"key": "status", "header": "state", "width": 8},
            {"key": "worktree", "header": "worktree", "width": 8},
            {"key": "worktree_title", "header": "task", "width": 28},
        ],
    }
    (d / "agent-codespaces.json").write_text(_json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows: list[_Record] = [
        {"id": "cs1", "display": "my-feature", "status": "RUNNING",
         "worktree": "3bac", "group": "web-cs @ acct1"},
        {"id": "cs2", "display": "other", "status": "STALE",
         "worktree": "", "group": "web-cs @ acct1"},
    ]
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            scr.data = [{"id4": "3bac", "title": "Add browser-mint to auth"}]
            scr._pivot_runtimes[scr.registered_pivots[0].name] = _FakeRuntime(rows)
            scr.htab = scr.htabs.index("CodeSpaces")
            scr.sel = model.default_sel()
            scr.refresh()
            await pilot.pause()

            plain = pcap.screen_to_text(scr)
            assert "web-cs @ acct1" in plain
            assert "Add browser-mint to auth" in plain
            assert "my-feature" in plain

    asyncio.run(run())


def test_palette_style_reuses_worktree_state_palette() -> None:
    from worktree_manager.production_picker.picker_tui.engine import (
        C_STATE,
        _palette_style as legacy_palette_style,
    )
    _palette_style = cast(Callable[[str, str], str], legacy_palette_style)
    # The 'state' palette REUSES the Worktrees C_STATE colours.
    assert _palette_style("state", "RUNNING") == C_STATE["ACTIVE"]
    assert _palette_style("state", "stale") == C_STATE["WIP"]   # case-insensitive
    assert _palette_style("state", "STOPPED") == C_STATE["UNUSED"]
    # Raw worktree state names pass through the same palette.
    assert _palette_style("state", "DIRTY") == C_STATE["DIRTY"]
    # Unknown palette / value -> no style (falls back to the column's literal).
    assert _palette_style("nope", "RUNNING") == ""
    assert _palette_style("state", "???") == ""


def test_palette_style_task_phase_distinguishes_paused_from_suspended() -> None:
    """Phase 7 follow-up (2026-09-29): a durable operator-set pause hold
    ("Paused") must render with its own colour, never the same as a
    system-Suspended task's teal or a Blocked task's amber."""
    from worktree_manager.production_picker.picker_tui.engine import (
        C_STATE,
        _palette_style as legacy_palette_style,
    )
    _palette_style = cast(Callable[[str, str], str], legacy_palette_style)
    assert _palette_style("task_phase", "PAUSED") == C_STATE["ORPHAN"]
    assert _palette_style("task_phase", "paused") == C_STATE["ORPHAN"]
    assert _palette_style("task_phase", "SUSPENDED") == C_STATE["CONVO"]
    assert _palette_style("task_phase", "PAUSED") != _palette_style(
        "task_phase", "SUSPENDED"
    )
    assert _palette_style("task_phase", "PAUSED") != _palette_style(
        "task_phase", "BLOCKED"
    )


def test_codespaces_state_column_is_colour_coded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CodeSpaces STATE column renders each status in the reused Worktrees
    palette (a RUNNING cell carries the ACTIVE colour in the ANSI capture)."""
    import json as _json

    from worktree_manager.production_picker.picker_tui import pivots as pivots_mod
    from worktree_manager.production_picker.picker_tui.engine import C_STATE

    d = tmp_path / "pivots"
    d.mkdir()
    manifest = {
        "label": "CodeSpaces", "after": "Worktrees", "scope": "account",
        "list": [sys.executable],
        "columns": [
            {"key": "display", "header": "codespace", "width": 20},
            {"key": "status", "header": "state", "width": 8, "palette": "state"},
        ],
    }
    (d / "agent-codespaces.json").write_text(_json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv(pivots_mod.PIVOTS_DIR_ENV, str(d))

    rows: list[_Record] = [{"id": "cs1", "display": "feat", "status": "RUNNING"}]
    src = _fixture_source()

    def _rgb(style: str) -> str:
        from rich.style import Style
        c = Style.parse(style).color
        assert c is not None
        t = c.get_truecolor()
        return f"{t.red};{t.green};{t.blue}"

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 36)) as pilot:
            scr = app.query_one(PickerScreen)
            model = _section_model(scr)
            scr.machine_idx = model.local_index()
            scr._pivot_runtimes[scr.registered_pivots[0].name] = _FakeRuntime(rows)
            scr.htab = scr.htabs.index("CodeSpaces")
            scr.sel = model.default_sel()
            scr.refresh()
            await pilot.pause()
            ansi = pcap.screen_to_ansi(scr)
            # The ACTIVE (RUNNING) truecolor appears in the coloured capture.
            assert _rgb(C_STATE["ACTIVE"]) in ansi

    asyncio.run(run())


# ── idle-liveness self-exit (copilot-extensions#2761 follow-up) ──────────────
# A bare Picker invocation whose owning terminal is torn down mid-session
# (rather than never having one at all, which `run_tui_picker`'s isatty()
# gate already rejects at spawn) previously had nothing to bound its
# lifetime: no real input ever arrives again, and the process sits resident
# indefinitely. These tests exercise the App-level idle-check independent of
# any real terminal teardown (which is not reproducible in a headless test
# harness) by manipulating the tracked activity timestamp directly.


def test_idle_timeout_exits_with_no_result_when_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Picker whose last recorded input activity is older than the
    configured idle timeout self-exits with no launch decision -- the same
    outcome as the user confirming "quit" without selecting anything."""
    from worktree_manager.production_picker.picker_tui import engine as eng

    monkeypatch.setattr(eng, "IDLE_TIMEOUT_SECS", 60.0)
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)):
            app._last_input_activity = time.monotonic() - 3600
            app._check_idle_timeout()
            assert app.result is None

    asyncio.run(run())


def test_idle_timeout_does_not_exit_when_recently_active(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Picker with recent activity must never be exited by the idle check,
    regardless of how frequently the periodic timer polls it."""
    from worktree_manager.production_picker.picker_tui import engine as eng

    monkeypatch.setattr(eng, "IDLE_TIMEOUT_SECS", 60.0)
    src = _fixture_source()
    exited: list[bool] = []

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)):
            monkeypatch.setattr(app, "exit", lambda *a, **k: exited.append(True))
            app._last_input_activity = time.monotonic()
            app._check_idle_timeout()

    asyncio.run(run())
    assert exited == []


def test_idle_timeout_disabled_by_nonpositive_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """`AGENT_WORKTREES_PICKER_IDLE_TIMEOUT_SECONDS <= 0` disables the check
    entirely, mirroring `_poll_secs`'s own disable idiom -- a Picker must
    never self-exit no matter how long it sits with no configured timeout."""
    from worktree_manager.production_picker.picker_tui import engine as eng

    monkeypatch.setattr(eng, "IDLE_TIMEOUT_SECS", 0.0)
    src = _fixture_source()
    exited: list[bool] = []

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)):
            monkeypatch.setattr(app, "exit", lambda *a, **k: exited.append(True))
            app._last_input_activity = time.monotonic() - 10_000_000
            app._check_idle_timeout()

    asyncio.run(run())
    assert exited == []


def test_real_key_press_resets_idle_activity_clock() -> None:
    """A genuine key event -- what the App's own `on_event` override is
    supposed to treat as activity -- must push the tracked timestamp forward,
    proving the idle clock is wired to real input and not just app startup."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            app._last_input_activity = time.monotonic() - 10_000
            before = app._last_input_activity
            await pilot.press("down")
            assert app._last_input_activity > before

    asyncio.run(run())


def test_background_poll_timer_does_not_count_as_activity() -> None:
    """The screen's own frequent internal repaint tick (`_tick`, 100ms) must
    NOT reset the idle-activity clock -- only real input events may, or the
    idle timeout could never fire in a picker just sitting open and
    rendering."""
    src = _fixture_source()

    async def run() -> None:
        app = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr = app.query_one(PickerScreen)
            app._last_input_activity = time.monotonic() - 10_000
            before = app._last_input_activity
            # Let the screen's own internal 100ms tick fire several times.
            scr._tick()
            scr._tick()
            await pilot.pause()
            assert app._last_input_activity == before

    asyncio.run(run())


def test_idle_timeout_secs_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """`AGENT_WORKTREES_PICKER_IDLE_TIMEOUT_SECONDS` overrides the default,
    and a malformed value degrades to the documented default rather than
    raising -- mirroring `_poll_secs`'s own malformed-value behavior."""
    from worktree_manager.production_picker.picker_tui import engine as eng

    monkeypatch.setenv("AGENT_WORKTREES_PICKER_IDLE_TIMEOUT_SECONDS", "120")
    assert eng._idle_timeout_secs() == 120.0

    monkeypatch.setenv("AGENT_WORKTREES_PICKER_IDLE_TIMEOUT_SECONDS", "not-a-number")
    assert eng._idle_timeout_secs() == 1800.0
