"""Strict-typed regressions for non-blocking form confirmation toasts."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from pathlib import Path
import sys
from typing import Any

import pytest
from textual.widgets import Input  # type: ignore[import-not-found]

from worktree_manager.form_requests import recovery_records
from worktree_manager.production_picker.picker_tui import (
    engine_form_requests as requests,
    pivots,
)
from worktree_manager.production_picker.picker_tui.configuration_form import CommandResultScreen
from worktree_manager.production_picker.picker_tui.engine import PickerApp, PickerScreen
from worktree_manager.production_picker.picker_tui.pivot_manifest import PivotAction, RegisteredPivot
from worktree_manager.production_picker.picker_tui.steering import SubmitErrorScreen
from worktree_manager.production_picker.picker_tui.steering_form import PivotFormScreen

pytestmark = pytest.mark.contract("worktree_manager.form_requests")

SPEC: dict[str, Any] = {
    "prepare": ["provider", "prepare", "{task_id}", "{request_id}", "{json.owner_scope}", "{fields}"],
    "receipt": ["provider", "receipt", "{json.prepared_request}"],
    "scope_from": "owner_scope",
    "prepared_scope_from": "scope",
    "identity_from": "id",
}


def _provider(tmp_path: Path, *, mode: str = "ok") -> RegisteredPivot:
    script = tmp_path / "provider.py"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        f"mode = {mode!r}\n"
        "op = sys.argv[1]\n"
        "if op == 'prepare':\n"
        "    if mode == 'prepare-fail':\n"
        "        sys.stderr.write('prepare refused [red]plain\\n')\n"
        "        raise SystemExit(1)\n"
        "    task_id, req_id, scope = sys.argv[2], sys.argv[3], json.loads(sys.argv[4])\n"
        "    print(json.dumps({'id': req_id, 'scope': scope, 'task': task_id}))\n"
        "elif op == 'submit':\n"
        "    if mode == 'submit-fail':\n"
        "        sys.stderr.write('accepted response lost [red]plain\\n')\n"
        "        raise SystemExit(1)\n"
        "    if mode == 'json-receipt':\n"
        "        print(json.dumps({'receipt': {'acceptance': {'request_id': 'r1'}, 'wake_status': 'delivered'}}, indent=2, sort_keys=True))\n"
        "    else:\n"
        "        print('steer recorded [red]plain')\n",
        encoding="utf-8",
    )
    prefix = [sys.executable, str(script)]
    raw: dict[str, Any] = {
        "schema_version": 1,
        "label": "Tasks",
        "list": [*prefix, "list", "--machine", "{machine}"],
        "actions": [
            {
                "key": "steer",
                "label": "Steer — read the card & answer",
                "kind": "form",
                "result_view": "text",
                "fields_from": "card.fields",
                "request": {
                    **deepcopy(SPEC),
                    "prepare": [*prefix, *SPEC["prepare"][1:]],
                    "receipt": [*prefix, *SPEC["receipt"][1:]],
                },
                "run": [*prefix, "submit", "{json.prepared_request}"],
            }
        ],
    }
    return pivots.parse_manifest(raw, name="tasks", source_path=str(tmp_path / "tasks.json"))


def _steer_action(reg: RegisteredPivot) -> PivotAction:
    return next(a for a in reg.actions if a.key == "steer")


def _row(task_id: str, title: str) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "machine": "host",
        "owner_scope": {"installation": "inst-1", "queue": "q-1", "machine": "host"},
        "card": {
            "title": title,
            "body": f"Body for {title}",
            "fields": [{"name": "answer", "type": "text"}],
        },
    }


@pytest.mark.parametrize("mode", ["ok", "json-receipt", "submit-fail", "prepare-fail"])
def test_confirm_shows_in_flight_and_receipt_toasts_without_hijacking_next_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from test_config_actions import _wait
    from test_picker_tui import _fixture_source, _wait_for_initial_setup

    directory = tmp_path / "drafts"
    monkeypatch.setenv("AGENT_WORKTREES_STEER_DRAFTS", str(directory))
    reg = _provider(tmp_path, mode=mode)
    action = _steer_action(reg)
    monkeypatch.setattr(requests, "current_request_registrations", lambda: [reg])

    async def run() -> None:
        app = PickerApp(_fixture_source(), live=False)  # type: ignore[no-untyped-call]
        notices: list[tuple[str, dict[str, Any]]] = []
        orig_notify = app.notify

        def _capture_notify(message: str, **kwargs: Any) -> None:
            notices.append((message, kwargs))
            orig_notify(message, **kwargs)

        monkeypatch.setattr(app, "notify", _capture_notify)

        async with app.run_test() as pilot:
            picker = app.query_one(PickerScreen)
            await _wait_for_initial_setup(pilot, picker)
            runtime = picker._pivot_runtime(reg)
            refreshed: list[str] = []
            monkeypatch.setattr(runtime, "ensure", lambda scope: refreshed.append(scope))

            held: list[tuple[str, Any, Any, dict[str, Any]]] = []
            real_run_bg = picker._run_bg

            def _hold_prepare(label: str, work: Any, done: Any = None, **kwargs: Any) -> None:
                if label == "Preparing original request":
                    held.append((label, work, done, kwargs))
                else:
                    real_run_bg(label, work, done, **kwargs)

            monkeypatch.setattr(picker, "_run_bg", _hold_prepare)

            rec_a = _row("task-a", "Card A")
            picker._open_pivot_form(reg, action, rec_a, rec_a, "Card A")
            await _wait(pilot, lambda: isinstance(app.screen, PivotFormScreen))  # type: ignore[no-untyped-call]
            form_a: Any = app.screen
            form_a.query_one(Input).value = "Answer for A"
            form_a._confirm()

            # Immediately returns to Tasks with an ephemeral in-flight toast.
            await _wait(pilot, lambda: bool(held) and app.screen is picker.screen)  # type: ignore[no-untyped-call]
            assert any("Submitting Card A" in msg for msg, _kw in notices)
            assert all(kw.get("markup") is False for _msg, kw in notices)

            # User opens Card B and starts typing while Card A is still in flight.
            rec_b = _row("task-b", "Card B")
            picker._open_pivot_form(reg, action, rec_b, rec_b, "Card B")
            await _wait(pilot, lambda: isinstance(app.screen, PivotFormScreen))  # type: ignore[no-untyped-call]
            form_b: Any = app.screen
            form_b.query_one(Input).value = "In-progress edit on B"

            # Release Card A's background prepare + submit.
            label, work, done, kwargs = held.pop()
            monkeypatch.setattr(picker, "_run_bg", real_run_bg)
            real_run_bg(label, work, done, **kwargs)

            await _wait(pilot, lambda: len(notices) >= 2)  # type: ignore[no-untyped-call]
            # Card B must remain undisturbed on top -- never hijacked by a modal.
            assert app.screen is form_b
            assert not isinstance(app.screen, (CommandResultScreen, SubmitErrorScreen))
            assert form_b.query_one(Input).value == "In-progress edit on B"

            final_msg, final_kw = notices[-1]
            assert final_kw.get("markup") is False
            if mode == "ok":
                assert "[red]plain" in final_msg
                assert final_kw.get("severity") == "information"
                assert "command completed" in final_msg
                assert "steer recorded" in final_msg
                assert "Ctrl+Shift+R" in final_msg
                assert refreshed == ["host"]
                assert not form_a._draft_path().exists()
                assert len([r for r in recovery_records(directory) if not r[2]]) == 1
            elif mode == "json-receipt":
                assert final_kw.get("severity") == "information"
                assert "Card A — command completed" in final_msg
                assert '"receipt": {' not in final_msg
                assert "Ctrl+Shift+R" in final_msg
                assert refreshed == ["host"]
                assert not form_a._draft_path().exists()
                assert len([r for r in recovery_records(directory) if not r[2]]) == 1
            elif mode == "submit-fail":
                assert "[red]plain" in final_msg
                assert final_kw.get("severity") == "error"
                assert "command failed" in final_msg
                assert "accepted response lost" in final_msg
                assert "Ctrl+Shift+R" in final_msg
                assert refreshed == []
                assert form_a._draft_path().exists()
                assert len([r for r in recovery_records(directory) if not r[2]]) == 1
            else:
                assert "[red]plain" in final_msg
                assert final_kw.get("severity") == "error"
                assert "prepare refused" in final_msg
                assert "No submit invoked" in final_msg
                assert refreshed == []
                assert form_a._draft_path().exists()
                assert [r for r in recovery_records(directory) if not r[2]] == []

    asyncio.run(run())


def test_draft_cleanup_oserror_reports_warning_toast_without_hijacking_next_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_config_actions import _wait
    from test_picker_tui import _fixture_source, _wait_for_initial_setup

    directory = tmp_path / "drafts"
    monkeypatch.setenv("AGENT_WORKTREES_STEER_DRAFTS", str(directory))
    reg = _provider(tmp_path, mode="json-receipt")
    action = _steer_action(reg)
    monkeypatch.setattr(requests, "current_request_registrations", lambda: [reg])

    async def run() -> None:
        app = PickerApp(_fixture_source(), live=False)  # type: ignore[no-untyped-call]
        notices: list[tuple[str, dict[str, Any]]] = []
        orig_notify = app.notify

        def _capture_notify(message: str, **kwargs: Any) -> None:
            notices.append((message, kwargs))
            orig_notify(message, **kwargs)

        monkeypatch.setattr(app, "notify", _capture_notify)

        async with app.run_test() as pilot:
            picker = app.query_one(PickerScreen)
            await _wait_for_initial_setup(pilot, picker)
            runtime = picker._pivot_runtime(reg)
            monkeypatch.setattr(runtime, "ensure", lambda _scope: None)

            held: list[tuple[str, Any, Any, dict[str, Any]]] = []
            real_run_bg = picker._run_bg

            def _hold_prepare(label: str, work: Any, done: Any = None, **kwargs: Any) -> None:
                if label == "Preparing original request":
                    held.append((label, work, done, kwargs))
                else:
                    real_run_bg(label, work, done, **kwargs)

            monkeypatch.setattr(picker, "_run_bg", _hold_prepare)

            rec_a = _row("task-a", "Card A")
            picker._open_pivot_form(reg, action, rec_a, rec_a, "Card A")
            await _wait(pilot, lambda: isinstance(app.screen, PivotFormScreen))  # type: ignore[no-untyped-call]
            form_a: Any = app.screen
            form_a.query_one(Input).value = "Answer for A"
            form_a._confirm()

            await _wait(pilot, lambda: bool(held) and app.screen is picker.screen)  # type: ignore[no-untyped-call]
            draft_a = form_a._draft_path()
            assert draft_a.exists()

            # Simulate an OSError when unlinking Card A's local draft after submit succeeds.
            real_unlink = Path.unlink

            def _fail_draft_unlink(self: Path, missing_ok: bool = False) -> None:
                if self == draft_a:
                    raise PermissionError("draft locked")
                real_unlink(self, missing_ok=missing_ok)

            monkeypatch.setattr(Path, "unlink", _fail_draft_unlink)

            rec_b = _row("task-b", "Card B")
            picker._open_pivot_form(reg, action, rec_b, rec_b, "Card B")
            await _wait(pilot, lambda: isinstance(app.screen, PivotFormScreen))  # type: ignore[no-untyped-call]
            form_b: Any = app.screen
            form_b.query_one(Input).value = "Still editing B"

            label, work, done, kwargs = held.pop()
            monkeypatch.setattr(picker, "_run_bg", real_run_bg)
            real_run_bg(label, work, done, **kwargs)

            await _wait(pilot, lambda: len(notices) >= 3)  # type: ignore[no-untyped-call]
            assert app.screen is form_b
            assert not isinstance(app.screen, (CommandResultScreen, SubmitErrorScreen))
            assert form_b.query_one(Input).value == "Still editing B"
            assert draft_a.exists()
            assert any(
                kw.get("severity") == "warning" and "draft locked" in msg
                for msg, kw in notices
            )

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["ok", "json-receipt"])
def test_observation_persistence_warning_takes_priority_over_command_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    from test_config_actions import _wait
    from test_picker_tui import _fixture_source, _wait_for_initial_setup

    directory = tmp_path / "drafts"
    monkeypatch.setenv("AGENT_WORKTREES_STEER_DRAFTS", str(directory))
    reg = _provider(tmp_path, mode=mode)
    action = _steer_action(reg)
    monkeypatch.setattr(requests, "current_request_registrations", lambda: [reg])

    def _fail_observe(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(requests, "observe_request", _fail_observe)

    async def run() -> None:
        app = PickerApp(_fixture_source(), live=False)  # type: ignore[no-untyped-call]
        notices: list[tuple[str, dict[str, Any]]] = []
        orig_notify = app.notify

        def _capture_notify(message: str, **kwargs: Any) -> None:
            notices.append((message, kwargs))
            orig_notify(message, **kwargs)

        monkeypatch.setattr(app, "notify", _capture_notify)

        async with app.run_test() as pilot:
            picker = app.query_one(PickerScreen)
            await _wait_for_initial_setup(pilot, picker)
            runtime = picker._pivot_runtime(reg)
            monkeypatch.setattr(runtime, "ensure", lambda _scope: None)

            rec_a = _row("task-a", "Card A")
            picker._open_pivot_form(reg, action, rec_a, rec_a, "Card A")
            await _wait(pilot, lambda: isinstance(app.screen, PivotFormScreen))  # type: ignore[no-untyped-call]
            form_a: Any = app.screen
            form_a.query_one(Input).value = "Answer for A"
            form_a._confirm()

            await _wait(pilot, lambda: len(notices) >= 2)  # type: ignore[no-untyped-call]
            assert app.screen is picker.screen
            final_msg, final_kw = notices[-1]
            assert final_kw.get("severity") == "error"
            assert final_kw.get("markup") is False
            assert "local observation could not be retained" in final_msg
            assert "disk full" in final_msg
            assert "Check the owner's receipt via Ctrl+Shift+R" in final_msg
            assert "command failed: steer recorded" not in final_msg
            assert '"receipt": {' not in final_msg

    asyncio.run(run())
