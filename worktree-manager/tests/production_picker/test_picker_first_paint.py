"""First-paint regressions carried forward from the bundled picker."""

from __future__ import annotations

import importlib
import json
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Protocol

import pytest

if TYPE_CHECKING:
    from rich.text import Text
    from typing_extensions import TypedDict, Unpack

    from worktree_manager.production_picker.picker_tui.data_ssh import LiveLoader, Source
    from worktree_manager.production_picker.picker_tui.engine import PickerScreen

    class _ThreadOptions(TypedDict, total=False):
        name: str
        daemon: bool

_Record = dict[str, object]
_MachineKey = tuple[str, str]
_TabKey = str | tuple[str | None, str | None] | None


class _BootstrapLoader(Protocol):
    def records(self) -> list[_Record]: ...
    def authoritative_source_ids(self) -> set[str]: ...
    def counts(self) -> tuple[int, int, int]: ...


class _FirstPaintAccess(Protocol):
    def setup_sync_for_tests(self) -> None: ...
    def _setup_live_pivots(self) -> None: ...
    def _prewarm_machine_key_map(self) -> None: ...
    def _machine_key_map(self) -> dict[str, str]: ...
    def _setup_skeleton(self) -> None: ...
    def tab_bar(self, width: int, focused: bool, /) -> Text: ...
    def machine_state(self, index: int, /) -> str: ...
    def local_index(self) -> int: ...
    def is_all(self) -> bool: ...
    def new_worktree_row(self, width: int, focus: bool, active_index: int, /) -> Text: ...
    def on_mount(self) -> None: ...
    def _after_first_refresh(self) -> None: ...
    def _load_config_cache_scope(self) -> AbstractContextManager[object]: ...
    def _prepare_live_source(self, snapshot: object, /) -> _Record: ...
    def _setup_live_async(self) -> None: ...
    def _apply_from_worker(self, callback: Callable[[], None], /) -> None: ...
    def _apply_live_source(self, prepared: _Record, loader: _BootstrapLoader, /) -> None: ...
    def _rotate_machine(self, delta: int, /) -> None: ...
    def _current_tab_key(self) -> _TabKey: ...
    def _activate_current_machine_tab(
        self, previous: _TabKey = None, previous_all: bool = False, /,
    ) -> None: ...


def _first_paint(screen: PickerScreen) -> _FirstPaintAccess:
    return screen


class _SourceFactory(Protocol):
    def __call__(
        self, machine: str, env: str, argv: list[str] | None, /, *,
        local: bool = False, ready: bool = True, alias: str = "",
    ) -> Source: ...


def _new_source(
    machine: str, env: str, argv: list[str] | None, *,
    local: bool = False, ready: bool = True, alias: str = "",
) -> Source:
    from worktree_manager.production_picker.picker_tui import data_ssh

    factory: _SourceFactory = data_ssh.Source
    return factory(machine, env, argv, local=local, ready=ready, alias=alias)


def _new_loader(sources: list[Source]) -> LiveLoader:
    from worktree_manager.production_picker.picker_tui import data_ssh

    factory: Callable[[list[Source]], LiveLoader] = data_ssh.LiveLoader
    return factory(sources)


class _LoaderRead(Protocol):
    def state(self, machine: str, env: str, /) -> str: ...
    def records_for_source(self, source_id: str, /) -> list[_Record]: ...
    def authoritative_source_ids(self) -> set[str]: ...


def _loader_read(loader: LiveLoader) -> _LoaderRead:
    return loader


class _StartLoader(Protocol):
    def __call__(self, loader: object, /, *, focus_keys: set[_MachineKey] | None) -> None: ...


def test_data_local_import_does_not_load_config(monkeypatch: pytest.MonkeyPatch) -> None:
    from worktree_manager.production_picker import project_config as cfg

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("load_config must not run at import")

    monkeypatch.setattr(cfg, "load_config", boom)
    sys.modules.pop("worktree_manager.production_picker.picker_tui.data_local", None)
    mod = importlib.import_module(
        "worktree_manager.production_picker.picker_tui.data_local"
    )
    assert mod.LOCAL
    assert mod.LOCAL_LABEL


def test_data_ssh_import_does_not_load_config(monkeypatch: pytest.MonkeyPatch) -> None:
    from worktree_manager.production_picker import project_config as cfg

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("load_config must not run at import")

    monkeypatch.setattr(cfg, "load_config", boom)
    sys.modules.pop("worktree_manager.production_picker.picker_tui.data_ssh", None)
    mod = importlib.import_module(
        "worktree_manager.production_picker.picker_tui.data_ssh"
    )
    assert mod.LOCAL_LABEL


def test_picker_init_skips_pivot_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("scan_pivot_registry must not run in __init__")

    monkeypatch.setattr(
        "worktree_manager.production_picker.picker_tui.pivots.scan_pivot_registry",
        boom,
    )

    class Src:
        LOCAL = ("host", "Win")

    screen = eng.PickerScreen(Src(), live=True)
    kinds = [d["kind"] for d in screen.pivots]
    assert "worktrees" in kinds


def test_setup_live_pivots_prewarms_optional_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_setup_live_pivots`` (already a background thread, alongside the
    pivot filesystem scan) must warm ``tasks.prewarm_optional_modules`` --
    see that function's own docstring for why: a registered pivot's first
    switch/render previously paid a real, synchronous multi-module import
    hitch on the render/key-handling thread, profiled at roughly 40% of the
    total switch latency -- exactly the momentary freeze reported against
    the Tasks pivot."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng
    from worktree_manager.production_picker.picker_tui import tasks as tasks_mod

    calls = []
    monkeypatch.setattr(tasks_mod, "prewarm_optional_modules", lambda: calls.append(1))

    class Src:
        LOCAL = ("host", "Win")

    screen = eng.PickerScreen(Src(), live=True)
    monkeypatch.setattr(screen, "_scan_pivot_payload", lambda: None)
    _first_paint(screen)._setup_live_pivots()

    assert calls == [1]


def test_setup_live_pivots_prewarm_starts_before_the_pivot_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same ordering requirement as ``setup_sync_for_tests()`` (see
    ``test_setup_sync_for_tests_prewarm_starts_before_the_pivot_scan``): even though
    ``_setup_live_pivots`` already runs off the render thread, starting the
    prewarm import before the scan (rather than after) maximizes its head
    start over the operator's first pivot-switch keypress, wall-clock-wise
    from mount."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng
    from worktree_manager.production_picker.picker_tui import tasks as tasks_mod

    order = []
    monkeypatch.setattr(
        tasks_mod, "prewarm_optional_modules", lambda: order.append("prewarm"))

    class Src:
        LOCAL = ("host", "Win")

    screen = eng.PickerScreen(Src(), live=True)

    def recording_scan() -> None:
        order.append("scan")
        return None

    monkeypatch.setattr(screen, "_scan_pivot_payload", recording_scan)
    _first_paint(screen)._setup_live_pivots()

    assert order == ["prewarm", "scan"], (
        "prewarm_optional_modules must start before _scan_pivot_payload, not after")


def test_setup_live_pivots_prewarms_machine_key_map(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_setup_live_pivots`` must also warm the machine-key-map RESULT (not
    just the ``data_ssh`` import): ``_machine_key_map()``'s underlying
    ``agent_worktrees.config.load_config()`` call is uncached and was
    profiled at several seconds on a machine with many registered repos --
    far more than the import cost alone. ``_prewarm_machine_key_map`` runs
    the actual compute on its own background thread (inlined here via a
    monkeypatched ``threading.Thread`` for a deterministic assertion) and
    applies the result via ``_apply_from_worker``."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    class InlineThread:
        def __init__(self, target: Callable[[], None], **_kwargs: object) -> None:
            self.target = target

        def start(self) -> None:
            self.target()

    monkeypatch.setattr(threading, "Thread", InlineThread)

    class Src:
        LOCAL = ("host", "Win")

    screen = eng.PickerScreen(Src(), live=True)
    monkeypatch.setattr(screen, "_scan_pivot_payload", lambda: None)

    from worktree_manager.production_picker.picker_tui import data_ssh
    monkeypatch.setattr(data_ssh, "machine_key_map", lambda: {"Host": "host"})

    assert screen._mkey_map is None
    _first_paint(screen)._setup_live_pivots()

    assert screen._mkey_map == {"Host": "host"}


def test_prewarm_machine_key_map_does_not_block_the_calling_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """``setup_sync_for_tests()`` must run ``_prewarm_machine_key_map``'s
    compute on a background thread, not inline -- a slow/cold
    ``load_config()`` call there must never reintroduce the freeze this
    exists to remove."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng
    from worktree_manager.production_picker.picker_tui import tasks as tasks_mod

    monkeypatch.setattr(tasks_mod, "prewarm_optional_modules", lambda: None)

    release = threading.Event()

    class Src:
        LOCAL = ("host", "Win")

        @staticmethod
        def machines() -> list[tuple[str, str, str, bool]]:
            return [("host Win", "host", "Win", True)]

        @staticmethod
        def load() -> list[_Record]:
            return []

    screen = eng.PickerScreen(Src(), live=False)

    from worktree_manager.production_picker.picker_tui import data_ssh

    def slow_machine_key_map() -> dict[str, str]:
        release.wait(timeout=5)
        return {"Host": "host"}

    monkeypatch.setattr(data_ssh, "machine_key_map", slow_machine_key_map)
    try:
        t0 = time.perf_counter()
        _first_paint(screen).setup_sync_for_tests()
        elapsed = time.perf_counter() - t0
    finally:
        release.set()  # let the worker thread's slow call unblock and finish

    assert elapsed < 1.0


def test_prewarm_machine_key_map_is_a_noop_once_already_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second call (e.g. a later 'r' reload) must not recompute the map
    once it's already resolved -- avoids paying the expensive
    ``load_config()`` call again for no reason."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    class Src:
        LOCAL = ("host", "Win")

    screen = eng.PickerScreen(Src(), live=True)
    screen._mkey_map = {"already": "resolved"}

    calls = []
    from worktree_manager.production_picker.picker_tui import data_ssh
    monkeypatch.setattr(data_ssh, "machine_key_map", lambda: calls.append(1))

    _first_paint(screen)._prewarm_machine_key_map()

    assert calls == []
    assert screen._mkey_map == {"already": "resolved"}


def test_machine_key_map_never_blocks_even_on_a_stuck_compute(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_machine_key_map()`` itself must NEVER call ``data_ssh.machine_key_map``
    (and its uncached, multi-second ``load_config()``) directly, even when
    nothing has prewarmed the result yet -- it degrades to ``{}`` immediately
    and only kicks the background prewarm as a safety net. This is the core
    of the fix: previously, an operator's pivot-switch keypress landing before
    the prewarm finished would still block on a fresh, uncached compute --
    reproduced here with a ``data_ssh.machine_key_map`` that never returns
    within the test's lifetime."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    class Src:
        LOCAL = ("host", "Win")

    screen = eng.PickerScreen(Src(), live=True)

    stuck = threading.Event()
    from worktree_manager.production_picker.picker_tui import data_ssh

    def never_returns() -> dict[str, str]:
        stuck.wait()  # blocks until the test itself releases it (or times out)
        return {"Host": "host"}

    monkeypatch.setattr(data_ssh, "machine_key_map", never_returns)
    try:
        t0 = time.perf_counter()
        result = _first_paint(screen)._machine_key_map()
        elapsed = time.perf_counter() - t0
    finally:
        stuck.set()  # let the background thread unblock and finish

    assert elapsed < 1.0
    assert result == {}


def test_prewarm_machine_key_map_does_not_spawn_a_second_thread_while_inflight(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Calling ``_prewarm_machine_key_map`` again while a previous call's
    background compute is still running must not spawn a second thread
    (and therefore not run the expensive compute twice concurrently)."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    class Src:
        LOCAL = ("host", "Win")

    screen = eng.PickerScreen(Src(), live=True)

    thread_starts = []
    real_thread = threading.Thread

    class TrackedThread:
        def __init__(self, target: Callable[[], None], **kwargs: Unpack[_ThreadOptions]) -> None:
            thread_starts.append(1)
            self._real = real_thread(target=target, **kwargs)

        def start(self) -> None:
            self._real.start()

        def join(self, timeout: float | None = None) -> None:
            self._real.join(timeout)

    monkeypatch.setattr(threading, "Thread", TrackedThread)

    release = threading.Event()
    from worktree_manager.production_picker.picker_tui import data_ssh

    def slow_machine_key_map() -> dict[str, str]:
        release.wait(timeout=5)
        return {"Host": "host"}

    monkeypatch.setattr(data_ssh, "machine_key_map", slow_machine_key_map)
    try:
        _first_paint(screen)._prewarm_machine_key_map()
        _first_paint(screen)._prewarm_machine_key_map()  # must be a no-op: already in flight
        assert thread_starts == [1]
    finally:
        release.set()



def test_setup_prewarms_optional_modules_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """``setup_sync_for_tests()`` -- the synchronous test helper for the
    shared non-live setup/reload path -- must warm the same modules as
    ``_setup_live_pivots``: a registered pivot can be *first discovered*
    here too (e.g. a plugin installed after the picker started, picked up on
    the next 'r' reload), and unlike ``_setup_live_pivots`` this helper
    still runs the setup/reload path synchronously either way (pre-existing
    pivot filesystem scan), so it must not be the one place left paying the
    import hitch on the UI thread."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng
    from worktree_manager.production_picker.picker_tui import tasks as tasks_mod

    calls = []
    monkeypatch.setattr(tasks_mod, "prewarm_optional_modules", lambda: calls.append(1))

    class Src:
        LOCAL = ("host", "Win")

        @staticmethod
        def machines() -> list[tuple[str, str, str, bool]]:
            return [("host Win", "host", "Win", True)]

        @staticmethod
        def load() -> list[_Record]:
            return []

    screen = eng.PickerScreen(Src(), live=False)
    calls.clear()  # __init__/on_mount may already have kicked setup-reload once
    _first_paint(screen).setup_sync_for_tests()

    assert calls == [1]


def test_setup_sync_for_tests_prewarm_starts_before_the_pivot_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """``setup_sync_for_tests()`` must kick off the
    ``prewarm_optional_modules`` thread
    BEFORE running the (potentially slow, synchronous) pivot-registry scan,
    not after it.

    The prewarm thread exists purely to give ``data_ssh``'s import a head
    start over the operator's first pivot-switch keypress (see
    ``prewarm_optional_modules``'s own docstring). If
    ``setup_sync_for_tests()`` runs the scan first and only starts the
    prewarm thread once the scan returns, the render thread is blocked for
    the scan's own duration AND the prewarm thread barely has a head start
    once input resumes -- the operator's very next keypress (often landing
    the instant the app looks responsive again) can still race the same
    import lock the prewarm was meant to avoid. This was reported as a live
    pivot-switch freeze even with the prewarm fix already in place;
    asserting the ordering here keeps a future edit from silently
    re-introducing it."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng
    from worktree_manager.production_picker.picker_tui import tasks as tasks_mod

    order = []
    monkeypatch.setattr(
        tasks_mod, "prewarm_optional_modules", lambda: order.append("prewarm"))

    class Src:
        LOCAL = ("host", "Win")

        @staticmethod
        def machines() -> list[tuple[str, str, str, bool]]:
            return [("host Win", "host", "Win", True)]

        @staticmethod
        def load() -> list[_Record]:
            return []

    screen = eng.PickerScreen(Src(), live=False)

    def recording_scan() -> None:
        order.append("scan")
        return None

    monkeypatch.setattr(screen, "_scan_pivot_payload", recording_scan)
    order.clear()  # __init__/on_mount may already have kicked setup-reload once
    _first_paint(screen).setup_sync_for_tests()

    assert order == ["prewarm", "scan"], (
        "prewarm_optional_modules must start before _scan_pivot_payload, not after")


def test_prewarm_optional_modules_imports_data_ssh_and_pivots(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unlike the call-count test above (which spies on the seam so
    ``_setup_live_pivots`` stays independently testable), this exercises the
    real function to confirm it actually imports ``data_ssh`` AND ``pivots``
    -- not merely *some* import. Spies on ``builtins.__import__`` (the
    function uses ``from . import data_ssh``/``pivots``) rather than
    popping the module from ``sys.modules``: popping doesn't clear the
    parent package's own cached attribute, so a subsequent ``from . import
    x`` can silently rebind the stale attribute without ever re-registering
    the module in ``sys.modules`` -- an import-system quirk that made an
    earlier version of this test spuriously fail."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import tasks as tasks_mod

    class InlineThread:
        def __init__(self, target: Callable[[], None], **_kwargs: object) -> None:
            self.target = target

        def start(self) -> None:
            self.target()

    monkeypatch.setattr(threading, "Thread", InlineThread)

    imported = []
    import builtins

    real_import = builtins.__import__

    def import_spy(name: str, globals: Mapping[str, object] | None=None, locals: Mapping[str, object] | None=None, fromlist: Sequence[str]=(), level: int=0) -> ModuleType:
        mod = real_import(name, globals, locals, fromlist, level)
        if level and fromlist:
            for item in fromlist:
                if item in ("data_ssh", "pivots"):
                    imported.append(item)
        return mod

    monkeypatch.setattr(builtins, "__import__", import_spy)

    tasks_mod.prewarm_optional_modules()

    assert "data_ssh" in imported
    assert "pivots" in imported


def test_prewarm_optional_modules_survives_import_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Best-effort: a broken/uninstallable optional module must not crash
    the background pivot-scan thread it shares with (#B pivot filesystem
    scan)."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import tasks as tasks_mod

    class InlineThread:
        def __init__(self, target: Callable[[], None], **_kwargs: object) -> None:
            self.target = target

        def start(self) -> None:
            self.target()

    monkeypatch.setattr(threading, "Thread", InlineThread)

    import builtins

    real_import = builtins.__import__

    def boom(name: str, globals: Mapping[str, object] | None=None, locals: Mapping[str, object] | None=None, fromlist: Sequence[str]=(), level: int=0) -> ModuleType:
        # ``from . import data_ssh`` calls ``__import__('', ..., ('data_ssh',),
        # 1)`` -- the relative-import ``name`` is empty and the submodule
        # shows up in ``fromlist``, not appended to ``name`` (an earlier
        # version of this test checked ``name.endswith(".data_ssh")``, which
        # never matched, so the simulated failure was never exercised).
        if level and "data_ssh" in fromlist:
            raise ImportError("simulated broken optional module")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", boom)

    tasks_mod.prewarm_optional_modules()  # must not raise


def test_prewarm_optional_modules_spawns_no_thread_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """``prewarm_optional_modules()`` itself must import inline (no nested
    thread of its own): ``_setup_live_pivots`` (already a background thread)
    relies on this call completing *before* it schedules the UI-thread
    ``apply()`` that installs/activates registered pivots -- spawning a
    second, independent thread here would race a keypress that lands on a
    registered pivot while that inner thread is still mid-import (CPython's
    per-module import lock would then block the render thread on the same
    import anyway, only shrinking the freeze window instead of closing it).
    A caller reachable from the UI thread (``setup_sync_for_tests()`` /
    ``_start_setup_reload_worker()``) is responsible for wrapping this call
    in its own worker thread instead -- see the sibling test below."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import tasks as tasks_mod

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("prewarm_optional_modules must not spawn a thread")

    monkeypatch.setattr(threading, "Thread", boom)

    tasks_mod.prewarm_optional_modules()  # must not raise


def test_setup_sync_for_tests_prewarm_call_does_not_block_the_calling_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``setup_sync_for_tests()`` -- the synchronous test helper for the
    shared non-live setup/reload path, which still runs on the calling
    thread -- must wrap ``tasks.prewarm_optional_modules()`` in its own
    worker thread, so a slow/cold import there cannot reintroduce the exact
    freeze the fix exists to remove."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng
    from worktree_manager.production_picker.picker_tui import tasks as tasks_mod

    release = threading.Event()

    def slow_prewarm() -> None:
        release.wait(timeout=5)

    monkeypatch.setattr(tasks_mod, "prewarm_optional_modules", slow_prewarm)

    class Src:
        LOCAL = ("host", "Win")

        @staticmethod
        def machines() -> list[tuple[str, str, str, bool]]:
            return [("host Win", "host", "Win", True)]

        @staticmethod
        def load() -> list[_Record]:
            return []

    screen = eng.PickerScreen(Src(), live=False)
    try:
        t0 = time.perf_counter()
        _first_paint(screen).setup_sync_for_tests()
        elapsed = time.perf_counter() - t0
    finally:
        release.set()  # let the worker thread's slow_prewarm unblock and finish

    assert elapsed < 1.0


def test_skeleton_does_not_touch_src_local(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng
    from worktree_manager.production_picker.picker_tui import data_local

    monkeypatch.setattr(data_local, "LOCAL", ("raw-hostname", "Win"))

    class Src:
        @property
        def LOCAL(self) -> _MachineKey:
            raise AssertionError("src.LOCAL must not run during skeleton paint")

    screen = eng.PickerScreen(Src(), live=True)
    _first_paint(screen)._setup_skeleton()
    assert screen.data == []
    assert screen.loader is None
    assert screen.machines
    assert screen.machines[1][:3] == ("Local Win", "raw-hostname", "Win")
    rendered = _first_paint(screen).tab_bar(100, True).plain
    assert "Local Win" in rendered
    assert "raw-hostname" not in rendered
    _first_paint(screen).local_index()
    assert _first_paint(screen).machine_state(0) == "ready"
    assert _first_paint(screen).machine_state(1) == "loading"


def test_skeleton_paint_renders_with_uncached_local_identity() -> None:
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    class Src:
        LOCAL = ("host", "Win")

    screen = eng.PickerScreen(Src(), live=True)
    assert screen._source_local is None
    assert _first_paint(screen).is_all()

    row = _first_paint(screen).new_worktree_row(80, True, 0)
    assert "…" in row.plain

    l1, _l2 = screen.topbar(80)
    assert "…" in l1.plain


@pytest.mark.parametrize("live", [False, True])
def test_first_refresh_callback_is_scheduled_in_every_mode(monkeypatch: pytest.MonkeyPatch, live: bool) -> None:
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    class Src:
        LOCAL = ("host", "Win")

    screen = eng.PickerScreen(Src(), live=live)
    deferred: list[Callable[[], None]] = []
    monkeypatch.setattr(screen, "_setup_skeleton", lambda: None)
    monkeypatch.setattr(screen, "_start_setup_reload_worker", lambda: None)
    monkeypatch.setattr(screen, "_finish_mount", lambda: None)
    monkeypatch.setattr(screen, "call_after_refresh", deferred.append)

    _first_paint(screen).on_mount()

    assert deferred == [screen._after_first_refresh]


def test_post_refresh_callback_starts_on_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    monkeypatch.delenv("AGENT_WORKTREES_PICKER_FRAME_HEALTH", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_LAUNCH_TRACE", raising=False)
    calls = []

    class InlineThread:
        def __init__(self, target: Callable[[], None], **kwargs: object) -> None:
            calls.append(("thread", kwargs))
            self.target = target

        def start(self) -> None:
            self.target()

    monkeypatch.setattr(threading, "Thread", InlineThread)
    screen = eng.PickerScreen(
        object(),
        live=False,
        after_first_refresh=lambda: calls.append(("callback", {})),
    )

    _first_paint(screen)._after_first_refresh()

    assert calls[0][0] == "thread"
    assert calls[0][1]["name"] == "pivot-action:Automatic maintenance"
    assert calls[1][0] == "callback"


def test_data_ssh_bootstrap_rows_skip_full_config(monkeypatch: pytest.MonkeyPatch) -> None:
    from worktree_manager.production_picker import project_config
    from worktree_manager.production_picker.picker_tui import data_local, data_ssh

    monkeypatch.setattr(
        project_config,
        "load_config",
        lambda: (_ for _ in ()).throw(
            AssertionError("bootstrap rows must not load full config")
        ),
    )
    monkeypatch.setattr(
        data_local,
        "load",
        lambda **kwargs: [kwargs],
    )

    bootstrap_rows: Callable[[], list[_Record]] = data_ssh.bootstrap_rows
    assert bootstrap_rows() == [{"classify": False}]


def test_load_config_cache_scope_reuses_one_session_per_picker() -> None:
    """``_load_config_cache_scope()`` must create the ConfigCacheSession ONCE
    per Picker instance and hand out the SAME session on every subsequent
    call -- that's what lets the roster thread, the pivot-prewarm thread,
    and a later manual 'r' reload all share one warm cache."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    class Src:
        LOCAL = ("host", "Win")

    screen = eng.PickerScreen(Src(), live=True)
    with _first_paint(screen)._load_config_cache_scope() as first:
        pass
    with _first_paint(screen)._load_config_cache_scope() as second:
        pass
    assert first is second


def test_load_config_cache_scope_shares_across_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session handed out by ``_load_config_cache_scope()`` is a plain
    object reference -- entering its ``.scope()`` from a second, real OS
    thread must reuse the same cached entries as the first thread, unlike a
    bare ``cached_load_config_scope()`` (thread-local by design)."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    class Src:
        LOCAL = ("host", "Win")

    screen = eng.PickerScreen(Src(), live=True)
    calls = []

    def fake_uncached(*_a: object, **_k: object) -> str:
        calls.append(1)
        return "config-value"

    from worktree_manager.production_picker import project_config as pm_cfg

    pm_cfg.clear_caches()
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(pm_cfg, "_read_yaml", fake_uncached)
            scoped.setattr(pm_cfg, "default_config_path", lambda *_a, **_k: Path("dummy-config.yaml"))
            results: list[object] = []
            with _first_paint(screen)._load_config_cache_scope():
                results.append(pm_cfg._load_project_yaml("demo"))

            def worker() -> None:
                with _first_paint(screen)._load_config_cache_scope():
                    results.append(pm_cfg._load_project_yaml("demo"))

            t = threading.Thread(target=worker)
            t.start()
            t.join()
    finally:
        pm_cfg.clear_caches()

    assert len(calls) == 1  # the second (real) thread's call hit the cache
    assert results == ["config-value", "config-value"]


def test_cache_only_local_load_skips_group_c_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    from worktree_manager import engine_client
    from worktree_manager.production_picker import context, engine_group_c
    from worktree_manager.production_picker.picker_tui import data_local

    monkeypatch.setattr(context, "project", lambda: "example")
    monkeypatch.setattr(
        engine_client,
        "list_worktree_rows",
        lambda *_args, **_kwargs: [{"id": "wt-a"}],
    )
    monkeypatch.setattr(
        engine_group_c,
        "picker_reconcile_local",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("cache-only first paint must not wait on Group C batch")
        ),
    )

    rows = data_local.load("host", "Win", classify=False)

    assert rows[0]["raw"]["id"] == "wt-a"


def test_prepare_live_source_warms_src_local_even_when_tabs_already_have_it() -> None:
    """``_prepare_live_source`` must touch ``self.src.LOCAL`` unconditionally,
    not only as a fallback when ``tabs`` scanning fails to find a local
    entry. On the real ``data_ssh`` source, every ``source_tabs()`` tab
    already carries its own ``"local"`` key, so the OLD code's
    ``if local is None: local = self.src.LOCAL`` fallback was dead in
    practice -- ``data_ssh.LOCAL`` (a PEP 562 module attribute resolved
    lazily on first access, then memoized forever) was never touched during
    startup at all. Its first REAL access then happened later, on the
    render thread -- e.g. ``_wt_submenu_verbs()``'s
    ``(machine, env) == self.src.LOCAL`` comparison on the operator's first
    Enter press of a worktree row -- reproducing as a synchronous,
    spinner-less UI freeze (#picker-menu-open-latency). This method already
    runs on the setup worker thread (off the render flow), so warming LOCAL
    here moves that one-time cost there instead."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    local_accesses = []

    class Src:
        REPO = "r"
        BRANCH = "b"

        @staticmethod
        def source_tabs(_snapshot: object=None) -> list[_Record]:
            # Mirrors data_ssh.source_tabs(): every tab already carries its
            # own "local" key, so `tabs` scanning alone would always find a
            # match and never fall through to the LOCAL fallback.
            return [
                {"label": "book2 Win", "machine": "book2", "env": "Win",
                 "ready": True, "local": True, "source_kind": "machine-ssh",
                 "source_id": None, "capabilities": {}},
            ]

        @staticmethod
        def setup_metadata(_snapshot: object) -> _Record:
            return {}

        @property
        def LOCAL(self) -> _MachineKey:
            local_accesses.append(1)
            return ("book2", "Win")

    screen = eng.PickerScreen(Src(), live=True)
    _first_paint(screen)._prepare_live_source(None)

    assert local_accesses, "self.src.LOCAL must be touched during _prepare_live_source"


def test_collect_setup_payload_warms_src_local_even_when_tabs_already_have_it() -> None:
    """The same fix as ``_prepare_live_source``'s (above), applied to
    ``_collect_setup_payload()`` -- the shared collector behind both the
    async ``_start_setup_reload_worker()`` (manual 'r' reload / live) path
    and the synchronous ``setup_sync_for_tests()`` path -- for defense in
    depth: whichever entrypoint runs first must not leave the same dead
    LOCAL fallback unwarmed."""
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    local_accesses = []

    class Src:
        REPO = "r"
        BRANCH = "b"

        @staticmethod
        def source_tabs(_snapshot: object=None) -> list[_Record]:
            return [
                {"label": "book2 Win", "machine": "book2", "env": "Win",
                 "ready": True, "local": True, "source_kind": "machine-ssh",
                 "source_id": None, "capabilities": {}},
            ]

        @staticmethod
        def make_loader(*_a: object, **_k: object) -> None:
            return None

        @staticmethod
        def load() -> list[_Record]:
            return []

        @property
        def LOCAL(self) -> _MachineKey:
            local_accesses.append(1)
            return ("book2", "Win")

    screen = eng.PickerScreen(Src(), live=False)
    _first_paint(screen).setup_sync_for_tests()

    assert local_accesses, "self.src.LOCAL must be touched during _collect_setup_payload"


def test_setup_live_async_records_failure() -> None:
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    class Src:
        LOCAL = ("host", "Win")

        @staticmethod
        def source_tabs(_snapshot: object=None) -> list[_Record]:
            return []

        @staticmethod
        def setup_metadata(_snapshot: object) -> _Record:
            return {}

        @staticmethod
        def make_loader(*_a: object, **_k: object) -> None:
            raise RuntimeError("roster exploded")

    screen = eng.PickerScreen(Src(), live=True)
    _first_paint(screen)._setup_skeleton()
    _first_paint(screen)._setup_live_async()
    assert "roster exploded" in screen.debug
    assert screen._busy_label is None
    assert screen._setup_error == "roster exploded"


def test_setup_live_async_reports_roster_failure_without_advisory_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    class InlineThread:
        def __init__(self, target: Callable[[], None], **_kwargs: object) -> None:
            self.target = target

        def start(self) -> None:
            self.target()

    class Src:
        LOCAL = ("host", "Win")

        @staticmethod
        def source_tabs(_snapshot: object=None) -> list[_Record]:
            return []

        @staticmethod
        def setup_metadata(_snapshot: object) -> _Record:
            return {}

        @staticmethod
        def bootstrap_rows() -> None:
            raise AssertionError("initial feed must not request advisory rows")

        @staticmethod
        def make_loader(*_a: object, **_k: object) -> None:
            raise RuntimeError("roster exploded")

    monkeypatch.setattr(threading, "Thread", InlineThread)
    screen = eng.PickerScreen(Src(), live=True)
    monkeypatch.setattr(screen, "_scan_pivot_payload", lambda: None)
    _first_paint(screen)._setup_skeleton()
    _first_paint(screen)._setup_live_async()

    assert screen.data == []
    assert "roster exploded" in screen.debug
    assert screen._busy_label is None
    assert screen._setup_error == "roster exploded"


def test_failed_worker_handoff_never_mutates_ui_off_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import engine as eng

    class App:
        @staticmethod
        def call_from_thread(_callback: Callable[[], None]) -> None:
            raise RuntimeError("app stopped")

    class Screen(eng.PickerScreen):
        pass

    class Src:
        LOCAL = ("host", "Win")

    monkeypatch.setattr(Screen, "app", property(lambda _screen: App()))
    screen = Screen(Src(), live=True)
    called = []

    worker = threading.Thread(
        target=lambda: _first_paint(screen)._apply_from_worker(lambda: called.append(True))
    )
    worker.start()
    worker.join()

    assert called == []


def test_partial_stream_merges_over_bootstrap_until_roster_is_authoritative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import derive
    from worktree_manager.production_picker.picker_tui import engine as eng

    def row(worktree_id: str, title: str) -> dict[str, object]:
        return derive.norm({"id": worktree_id, "title": title, "state": "wip"}, "host", "Win")

    class Loader:
        records_value = [row("cached-a", "live-a")]
        authoritative: set[str] = set()

        @classmethod
        def records(cls) -> list[_Record]:
            return cls.records_value

        @classmethod
        def authoritative_source_ids(cls) -> set[str]:
            return cls.authoritative

        @staticmethod
        def counts() -> tuple[int, int, int]:
            return (1, 0, 0)

    class Src:
        LOCAL = ("host", "Win")
        bucket = staticmethod(derive.bucket)

        @staticmethod
        def setup_metadata(_snapshot: object) -> _Record:
            raise AssertionError("source metadata must not run on the UI thread")

    prepared = {
        "tabs": [{
            "label": "host Win",
            "machine": "host",
            "env": "Win",
            "ready": True,
            "local": True,
            "source_kind": "machine-ssh",
            "source_id": "machine-ssh:host:win",
            "capabilities": {},
        }],
        "host_cols": [("host·Win", "host", "Win")],
        "target_envs": [("host", "Win")],
    }

    screen = eng.PickerScreen(Src(), live=True)
    _first_paint(screen)._setup_skeleton()
    screen.data = [row("cached-a", "cached-a"), row("cached-b", "cached-b")]
    screen.update_state = "idle"
    monkeypatch.setattr(screen, "_maybe_repoll", lambda: None)
    monkeypatch.setattr(screen, "_maybe_repoll_pivot", lambda: None)
    monkeypatch.setattr(screen, "refresh", lambda: None)

    _first_paint(screen)._apply_live_source(prepared, Loader())
    screen._tick()

    assert [row["title"] for row in screen.data] == ["live-a", "cached-b"]

    Loader.authoritative = {"machine-ssh:host:win"}
    screen._tick()

    assert [row["title"] for row in screen.data] == ["live-a"]
    assert screen.machine_idx == 1
    assert screen.host_cols == [("host·Win", "host", "Win")]


def test_stream_source_is_not_authoritative_until_done(monkeypatch: pytest.MonkeyPatch) -> None:
    from worktree_manager.production_picker.picker_tui import derive

    first_row = threading.Event()
    finish = threading.Event()
    head = {
        "schema_version": 1, "quality": "current", "generation": "a" * 32,
        "revision": 1, "observed_at": 1, "roster_count": 1, "selected_count": 1,
    }

    class Stdout:
        def __iter__(self) -> Iterator[str]:
            yield json.dumps({
                "type": "begin", "contract_version": 1, "projection": head, "selected_count": 1,
            })
            yield json.dumps({"type": "worktree", "projection": head, "wt": {"id": "wt-a"}})
            first_row.set()
            assert finish.wait(2)
            yield json.dumps({"type": "done", "projection": head})

    class Proc:
        stdout = Stdout()
        returncode = 0

        @staticmethod
        def communicate(timeout: float | None=None) -> tuple[str, str]:
            return "", ""

    source = _new_source(
        "host", "Win", ["agent-worktrees", "list"], local=True
    )
    loader = _new_loader([source])
    monkeypatch.setattr(loader, "_spawn_stream", lambda _argv: Proc())
    monkeypatch.setattr(
        derive,
        "norm",
        lambda wt, *_a, **_k: {
            "id4": wt["id"],
            "selection_id": f"{source.source_id}\x1f{wt['id']}",
            "source_id": source.source_id,
        },
    )

    worker = threading.Thread(
        target=loader._load_remote_stream, args=(source, 0)
    )
    worker.start()
    assert first_row.wait(2)

    assert _loader_read(loader).records_for_source(source.source_id) == []
    assert _loader_read(loader).authoritative_source_ids() == set()

    finish.set()
    worker.join(2)

    assert not worker.is_alive()
    assert _loader_read(loader).authoritative_source_ids() == {source.source_id}


# ── start_loader: focus_keys only when the loader's own signature accepts it ─

def test_start_loader_passes_focus_keys_when_supported() -> None:
    from worktree_manager.production_picker.picker_tui import engine_helpers

    calls = []

    class NewLoader:
        def start(self, focus_keys: set[_MachineKey] | None=None) -> None:
            calls.append(("new", focus_keys))

    start_loader: _StartLoader = engine_helpers.start_loader
    start_loader(NewLoader(), focus_keys={("book2", "Win")})

    assert calls == [("new", {("book2", "Win")})]


def test_start_loader_falls_back_for_a_signature_that_lacks_it() -> None:
    """An older engine's LiveLoader.start() takes no argument at all --
    detected from the signature, not by calling and catching TypeError (which
    would also swallow a real bug inside the current start())."""
    from worktree_manager.production_picker.picker_tui import engine_helpers

    calls = []

    class OldLoader:
        def start(self) -> None:
            calls.append("old")

    start_loader: _StartLoader = engine_helpers.start_loader
    start_loader(OldLoader(), focus_keys={("book2", "Win")})

    assert calls == ["old"]


def test_start_loader_does_not_mask_a_real_error_from_the_new_signature() -> None:
    """A genuine bug inside a focus_keys-supporting start() must propagate,
    never be silently reinterpreted as an old-engine signature mismatch and
    retried without focus_keys."""
    from worktree_manager.production_picker.picker_tui import engine_helpers

    class BrokenLoader:
        def start(self, focus_keys: set[_MachineKey] | None=None) -> None:
            raise TypeError("boom -- an unrelated bug, not a signature issue")

    with pytest.raises(TypeError, match="boom"):
        start_loader: _StartLoader = engine_helpers.start_loader
        start_loader(BrokenLoader(), focus_keys=None)


# ── PickerScreen integration: nav-driven activation/cancellation (#3447 #3) ──

def test_rotate_machine_promotes_destination_and_cancels_previous_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    """The end-to-end wiring _rotate_machine relies on: navigating onto a
    ping-only tab promotes it (ensure_loaded), and navigating further away
    cancels the tab just left (cancel_source) -- without disturbing the
    local tab or the "All" tab's own semantics."""
    import types as _types

    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import data_ssh, engine as eng

    local = _new_source("book2", "Win", None, local=True, ready=True)
    dev6 = _new_source(
        "dev6", "Win",
        data_ssh._argv_for("pwsh", "host-dev6", "dotfiles", classify=True),
        ready=True, alias="host-dev6",
    )
    cloud1 = _new_source(
        "cloud1", "Win",
        data_ssh._argv_for("pwsh", "host-cloud1", "dotfiles", classify=True),
        ready=True, alias="host-cloud1",
    )
    loader = _new_loader([local, dev6, cloud1])
    monkeypatch.setattr(loader, "_load_one", lambda s, gen=None: None)
    monkeypatch.setattr(
        threading, "Thread",
        lambda target, args=(), name=None, daemon=None: _types.SimpleNamespace(
            start=lambda: None),  # promoted but never actually resolves
    )
    # Local already resolved; dev6/cloud1 are ping-only (start()'s deferral).
    loader._state[local.cache_key] = "ready"
    loader._records[local.cache_key] = [{"id4": "aaaa"}]
    loader._pinged_only.update({dev6.cache_key, cloud1.cache_key})
    loader._state[dev6.cache_key] = "ready"
    loader._state[cloud1.cache_key] = "ready"

    class Src:
        LOCAL = ("book2", "Win")
        from worktree_manager.production_picker.picker_tui import derive as _derive
        bucket = staticmethod(_derive.bucket)
        for_machine = staticmethod(_derive.for_machine)

    scr = eng.PickerScreen(Src(), live=True)
    scr.loader = loader
    scr.data = []
    scr.source_tabs = [
        {"label": "All", "machine": None, "env": None, "ready": True,
         "source_kind": "all", "source_id": None, "local": False},
        {"label": "book2 Win", "machine": "book2", "env": "Win", "ready": True,
         "source_kind": "machine-ssh", "source_id": None, "local": True},
        {"label": "dev6 Win", "machine": "dev6", "env": "Win", "ready": True,
         "source_kind": "machine-ssh", "source_id": None, "local": False},
        {"label": "cloud1 Win", "machine": "cloud1", "env": "Win", "ready": True,
         "source_kind": "machine-ssh", "source_id": None, "local": False},
    ]
    scr.machines = [
        (t["label"], t["machine"], t["env"], t["ready"]) for t in scr.source_tabs
    ]
    scr.machine_idx = 1   # start on the local tab, like a real launch

    # Navigate onto dev6: promotes it (no longer ping-only, "loading").
    _first_paint(scr)._rotate_machine(1)
    assert scr.machine_idx == 2
    assert dev6.cache_key not in loader._pinged_only
    assert _loader_read(loader).state("dev6", "Win") == "loading"
    # Local, just left, is untouched (already resolved with real records).
    assert _loader_read(loader).records_for_source(local.cache_key) == [{"id4": "aaaa"}]

    # Navigate onto cloud1: promotes it, AND cancels dev6 (just left, still
    # unresolved) back to a ping-only placeholder.
    _first_paint(scr)._rotate_machine(1)
    assert scr.machine_idx == 3
    assert cloud1.cache_key not in loader._pinged_only
    assert _loader_read(loader).state("cloud1", "Win") == "loading"
    assert dev6.cache_key in loader._pinged_only
    assert _loader_read(loader).state("dev6", "Win") == "ready"          # re-armed, not stuck

    # Navigate to "All": ensure_all_loaded promotes every remaining ping-only
    # source (dev6, re-armed above) without touching already-loading cloud1.
    scr.machine_idx = 0
    _first_paint(scr)._activate_current_machine_tab(_first_paint(scr)._current_tab_key(), False)
    assert dev6.cache_key not in loader._pinged_only
    assert _loader_read(loader).state("dev6", "Win") == "loading"


def test_programmatic_all_view_selection_promotes_ping_only_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """A headless capture helper (``capture.py``'s ``capture_async`` /
    ``capture_frames_async`` / ``capture_modal_async``) selects the "All"
    view by assigning ``scr.machine_idx = 0`` directly, then calls
    ``scr._activate_current_machine_tab()`` (picker-lazy-per-machine-loading
    #round-6 finding) -- exactly like this test does. Without that call, a
    live aggregate capture would leave every deferred remote ping-only and
    silently omit their rows from the documented All view."""
    import types as _types

    pytest.importorskip("textual")
    from worktree_manager.production_picker.picker_tui import data_ssh, engine as eng

    local = _new_source("book2", "Win", None, local=True, ready=True)
    dev6 = _new_source(
        "dev6", "Win",
        data_ssh._argv_for("pwsh", "host-dev6", "dotfiles", classify=True),
        ready=True, alias="host-dev6",
    )
    loader = _new_loader([local, dev6])
    monkeypatch.setattr(loader, "_load_one", lambda s, gen=None: None)
    monkeypatch.setattr(
        threading, "Thread",
        lambda target, args=(), name=None, daemon=None: _types.SimpleNamespace(
            start=lambda: None),  # promoted but never actually resolves
    )
    loader._state[local.cache_key] = "ready"
    loader._records[local.cache_key] = [{"id4": "aaaa"}]
    loader._pinged_only.add(dev6.cache_key)
    loader._state[dev6.cache_key] = "ready"

    class Src:
        LOCAL = ("book2", "Win")
        from worktree_manager.production_picker.picker_tui import derive as _derive
        bucket = staticmethod(_derive.bucket)
        for_machine = staticmethod(_derive.for_machine)

    scr = eng.PickerScreen(Src(), live=True)
    scr.loader = loader
    scr.data = []
    scr.source_tabs = [
        {"label": "All", "machine": None, "env": None, "ready": True,
         "source_kind": "all", "source_id": None, "local": False},
        {"label": "book2 Win", "machine": "book2", "env": "Win", "ready": True,
         "source_kind": "machine-ssh", "source_id": None, "local": True},
        {"label": "dev6 Win", "machine": "dev6", "env": "Win", "ready": True,
         "source_kind": "machine-ssh", "source_id": None, "local": False},
    ]
    scr.machines = [
        (t["label"], t["machine"], t["env"], t["ready"]) for t in scr.source_tabs
    ]
    scr.machine_idx = 1   # a real launch starts on the local tab

    # Mirror capture.py's fix: set machine_idx=0 directly (view="all"), then
    # route it through the activation hook.
    scr.machine_idx = 0
    _first_paint(scr)._activate_current_machine_tab()

    assert dev6.cache_key not in loader._pinged_only
    assert _loader_read(loader).state("dev6", "Win") == "loading"
