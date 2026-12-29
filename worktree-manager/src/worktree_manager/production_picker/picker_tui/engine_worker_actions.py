"""Worktree-row actions for the remote workers a worktree supervises.

venue-pivots-ux "Supervised workers, seen from the worktree row": a worktree's
Actions menu lists each supervised worker (``Worker: <venue>``), which jumps to
that venue's own pivot row and opens *its* action menu, so every venue action
(Open, Inspect, Watch, Release, ...) stays provider-contributed. This module
also hosts the provider-neutral internal verbs those venue rows use:
``open-venue-window`` (attach in a NEW terminal window, never displacing the
Picker) and ``open-bridge-ui`` (the live-session web view).
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

WORKER_VERB_PREFIX = "Worker: "


def _sanitize_wt_title(title: object) -> str:
    clean = re.sub(r"[\x00-\x1f\x7f]+", " ", str(title or "")).strip()[:120]
    return clean.replace(";", r"\;")


def venue_window_argv(
    argv: Sequence[str],
    title: str,
    *,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    platform: str | None = None,
) -> list[str] | None:
    """The argv that runs ``argv`` in a NEW terminal window/tab, or ``None``
    when no supported way is available: a ``tmux new-window`` when the Picker
    runs inside tmux (psmux on Windows), else a Windows Terminal ``new-tab``.
    Pure given ``env``/``which``/``platform`` so it is unit-testable."""
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    tmux = which("tmux") if env.get("TMUX") else None
    if tmux:
        joined = subprocess.list2cmdline(argv) if platform == "win32" else shlex.join(argv)
        return [tmux, "new-window", "-n", title, joined]
    wt = which("wt") if platform == "win32" else None
    if wt:
        cmd = [wt, "-w", "0", "new-tab"]
        safe_title = _sanitize_wt_title(title)
        if safe_title:
            cmd.extend(["--title", safe_title, "--suppressApplicationTitle"])
        cmd.extend(["--", *argv])
        return cmd
    return None


class PickerScreenWorkerActionsMixin:
    """Supervised-worker menu entries and the venue-window internal verbs."""

    pivots: list[dict[str, Any]]
    htab: int
    btn_idx: int
    top: int
    sel: tuple[str, int]
    debug: str
    app: Any

    if TYPE_CHECKING:
        def _worktree_supervised_workers(self, rec: dict[str, Any]) -> list[dict[str, Any]]: ...
        def _reg_pivot(self) -> Any: ...
        def _task_rows(self) -> list[dict[str, Any]]: ...
        def default_sel(self) -> tuple[str, int]: ...
        def refresh(self) -> None: ...
        def _open_task_menu(self) -> None: ...
        def _open_venue(self, ctx: dict[str, Any]) -> tuple[bool, str]: ...
        def _run_bg(
            self, label: str, work: Callable[[], Any], done: Callable[[Any], None],
        ) -> None: ...

    def _worker_menu_verbs(
        self, rec: dict[str, Any],
    ) -> tuple[list[str], dict[str, dict[str, Any]]]:
        """``(labels, {label: worker})`` for ``rec``'s supervised workers, one
        ``Worker: <venue>`` verb each (duplicates dropped). Engine state only."""
        labels: list[str] = []
        by_label: dict[str, dict[str, Any]] = {}
        for worker in self._worktree_supervised_workers(rec):
            label = WORKER_VERB_PREFIX + (worker.get("label") or worker.get("id") or worker["pivot"])
            if label not in by_label:
                labels.append(label)
                by_label[label] = worker
        return labels, by_label

    def _open_worker_row(self, worker: dict[str, Any]) -> None:
        """Switch to the worker's venue pivot, focus its row, and open that
        row's own action menu. If the row isn't loaded in the current scope,
        land on the pivot and say so rather than guessing a row."""
        name = worker.get("pivot")
        idx = next((i for i, d in enumerate(self.pivots)
                    if getattr(d.get("pivot"), "name", None) == name), None)
        if idx is None:
            self.debug = f"worker: pivot {name} is not available"
            return
        self.htab, self.btn_idx, self.top = idx, 0, 0
        reg = self._reg_pivot()
        rows = self._task_rows()
        want = str(worker.get("id") or "")
        row = next((i for i, r in enumerate(rows)
                    if want and str(r.get(reg.id_field) or "") == want), None)
        if row is None:
            self.sel = self.default_sel()
            self.debug = f"worker: {want or name} is not loaded in this scope yet"
            self.refresh()
            return
        self.sel = ("T", row)
        self.refresh()
        self._open_task_menu()

    def _open_venue_window(self, ctx: dict[str, Any]) -> tuple[bool, str]:
        """Internal verb ``open-venue-window``: attach the venue's session with
        its provider's ``copilot <id>`` verb in a NEW window (the Picker stays
        put). Carries the row's ``effort`` claim owner when present, so an
        effort-claimed venue isn't refused as busy. With no supported window
        mechanism, falls back to ``open-venue`` (exit the Picker and attach)."""
        from ... import picker_review

        if picker_review.active():
            return False, picker_review.MESSAGE
        provider, venue = ctx.get("provider"), ctx.get("id")
        if not provider or not venue:
            return False, "missing provider/venue identity for this row"
        binstub = shutil.which(str(provider))
        if not binstub:
            return False, f"'{provider}' is not on PATH"
        argv = [binstub, "copilot", str(venue)]
        effort = str(ctx.get("effort") or "").strip()
        if effort:
            argv += ["--effort", effort]
        launch = venue_window_argv(argv, str(venue))
        if launch is None:
            return self._open_venue(ctx)
        try:
            subprocess.Popen(launch, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            return False, f"could not open a new window: {exc}"
        return True, f"opened {venue} in a new window"

    def _open_bridge_ui(self, _ctx: dict[str, Any]) -> tuple[bool, str]:
        """Internal verb ``open-bridge-ui``: open agent-bridge's live-session
        web view (it signs the browser in with a one-time code)."""
        from ... import picker_review

        if picker_review.active():
            return False, picker_review.MESSAGE
        bridge = shutil.which("agent-bridge")
        if not bridge:
            return False, "'agent-bridge' is not on PATH"
        try:
            subprocess.Popen([bridge, "ui"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            return False, f"could not start agent-bridge ui: {exc}"
        return True, "opening the live-session view"

    def _send_worker_message(self, ctx: dict[str, Any]) -> tuple[bool, str]:
        """Internal verb ``send-worker-message``: prompt for text and deliver it
        to the row's live session with ``agent-bridge send <sid> -`` (the text
        rides stdin, so no quoting reaches a shell shim), steering the running
        turn or interrupting it. The send runs off the render flow."""
        from ... import picker_review

        if picker_review.active():
            return False, picker_review.MESSAGE
        sid = str(ctx.get("session_id") or "").strip()
        if not sid:
            return False, "no live session on this venue to message"
        bridge = shutil.which("agent-bridge")
        if not bridge:
            return False, "'agent-bridge' is not on PATH"
        from .engine_worker_dialogs import WorkerMessageScreen

        target = str(ctx.get("title") or ctx.get("id") or sid)

        def _after(result: tuple[str, str] | None) -> None:
            if not result:
                self.debug = "message cancelled"
                return
            delivery, text = result
            argv = worker_message_argv(bridge, sid, delivery)

            def _work() -> tuple[bool, str]:
                proc = subprocess.run(argv, input=text, capture_output=True, text=True, timeout=60)
                return proc.returncode == 0, (proc.stdout or proc.stderr or "").strip()

            def _done(res: tuple[bool, str] | None) -> None:
                ok, out = res if res else (False, "send failed")
                verb = "interrupted" if delivery == "interrupt" else "steered"
                self.debug = (f"{verb} {target}" if ok
                              else f"message to {target} failed: {out.splitlines()[0][:80] if out else ''}")
                self.refresh()

            self._run_bg(f"Messaging {target}", _work, _done)

        self.app.push_screen(WorkerMessageScreen(target), _after)
        return True, f"message {target}"


def worker_message_argv(bridge: str, sid: str, delivery: str) -> list[str]:
    """``agent-bridge send`` argv for a stdin-borne message with the chosen
    delivery (``interrupt`` aborts the turn; anything else steers it)."""
    flag = "--interrupt" if delivery == "interrupt" else "--steer"
    return [bridge, "send", sid, "-", "--no-wait", flag]
