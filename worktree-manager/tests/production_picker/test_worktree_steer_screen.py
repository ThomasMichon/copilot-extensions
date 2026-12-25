"""Unit & headless Textual Pilot tests for Worktree-Level Steering UX."""

from __future__ import annotations

import asyncio
import io
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

pytest.importorskip("textual", reason="textual not installed (optional TUI dep)")

from textual.app import App  # type: ignore[import-not-found]
from textual.widgets import Input, RadioSet, SelectionList, Static  # type: ignore[import-not-found]

from worktree_manager.production_picker.picker_tui import worktree_steer_client as wsc
from worktree_manager.production_picker.picker_tui import worktree_steer_dispatch as wsd
from worktree_manager.production_picker.picker_tui import worktree_steer_screen as wss
from worktree_manager.production_picker.picker_tui.engine import (
    PickerApp,
    PickerScreen,
    PivotCardScreen,
    SubmitErrorScreen,
    WorktreeSteerAction,
    WorktreeSteerRecord,
    WorktreeSteerScreen,
)
from worktree_manager.production_picker.picker_tui.steering import (
    ResetConfirmScreen,
    SteerButtonRow,
)


def _sample_record(
    *,
    worktree_id: str = "demo-wt-1234",
    machine: str = "host-a-linux",
    repo: str = "github.com/example/demo",
    posture: wsc.WorktreeSteerPosture = "suspended_idle",
    status: str = "awaiting_steer",
    steering_revision: str = "rev-001",
    card: dict[str, Any] | None = None,
    card_draft: dict[str, Any] | None = None,
    card_draft_revision: int = 0,
    task_id: str | None = "task-42",
) -> WorktreeSteerRecord:
    default_card: dict[str, Any] = {
        "title": "Approve rollout scope",
        "status": "Waiting for scope choice",
        "body": "Choose the rollout scope and add optional notes.",
        "request_input": [
            {
                "name": "rollout_scope",
                "type": "choice",
                "options": ["full", "web-only"],
                "allow_other": True,
            },
            {
                "name": "web_target",
                "type": "text",
                "show_when": {"field": "rollout_scope", "equals": "web-only"},
            },
            {
                "name": "surfaces",
                "type": "multichoice",
                "options": ["cockpit", "tui"],
                "allow_other": True,
            },
            {
                "name": "notes",
                "type": "textarea",
            },
        ],
    }
    return WorktreeSteerRecord(
        id="steer-1",
        worktree_id=worktree_id,
        machine=machine,
        repo=repo,
        task_id=task_id,
        sender="worker-1",
        posture=posture,
        status=status,
        card=default_card if card is None else card,
        steering_revision=steering_revision,
        card_draft=card_draft,
        card_draft_revision=card_draft_revision,
        created_at=1700000000.0,
        updated_at=1700000100.0,
    )


class _ModalHost(App[None]):  # type: ignore[misc]
    def __init__(self, modal: WorktreeSteerScreen) -> None:
        super().__init__()
        self._modal = modal
        self.result: Any = "UNSET"

    def on_mount(self) -> None:
        self.push_screen(self._modal, self._done)

    def _done(self, result: WorktreeSteerAction | None) -> None:
        self.result = result


class _FixtureSource:
    LOCAL = ("HostA", "Linux")
    LOCAL_LABEL = "HostA Linux"

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def is_local(self, m: str, e: str) -> bool:
        return (m, e) == self.LOCAL

    def machines(self) -> list[tuple[str, str, str, bool]]:
        return [("HostA Linux", "HostA", "Linux", True)]

    def load(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def bucket(self, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        return (list(rows), [], [])

    def for_machine(
        self,
        rows: list[dict[str, Any]],
        m: str,
        e: str,
    ) -> list[dict[str, Any]]:
        return [r for r in rows if r.get("machine") == m and r.get("env") == e]


def _fixture_worktree(
    wid: str = "demo-wt-1234",
    *,
    title: str = "Demo Worktree",
    execution_machine: str = "hosta-linux",
) -> dict[str, Any]:
    return {
        "id": wid,
        "id4": wid.rsplit("-", 1)[-1],
        "title": title,
        "state": "ACTIVE",
        "bucket": "active",
        "machine": "HostA",
        "env": "Linux",
        "machine_env": "HostA Linux",
        "age": "5m",
        "age_secs": 300,
        "used": "1m",
        "used_at": "2026-12-17T12:00:00Z",
        "sess": "MUX(1)",
        "sess_turns": "1s 3t",
        "claims_summary": "",
        "cleanup_bucket": "active",
        "source_kind": "machine-ssh",
        "mux_live": True,
        "is_local": True,
        "raw": {
            "id": wid,
            "machine_identity_version": 1,
            "machine": "hosta",
            "environment": "linux",
            "platform": "linux",
            "execution_machine": execution_machine,
            "title": title,
        },
    }


def test_client_health_auth_and_conflict_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_headers: list[tuple[str, str, str | None]] = []

    def response(payload: object) -> io.BytesIO:
        return io.BytesIO(json.dumps(payload).encode())

    def _fake_open(req: urllib.request.Request, *, timeout: float) -> Any:
        assert "Authorization" not in req.headers
        seen_headers.append((req.get_method(), req.full_url, req.get_header("Authorization")))
        if req.full_url.endswith("/health"):
            return response({"status": "ok", "worktree_steering": 1})
        if req.full_url.endswith("/submit"):
            err_body = io.BytesIO(json.dumps({"detail": "steering_revision changed; reload"}).encode("utf-8"))
            raise urllib.error.HTTPError(
                req.full_url, 409, "Conflict", hdrs={}, fp=err_body  # type: ignore[arg-type]
            )
        if "/worktree-steers?" in req.full_url:
            return response([
                {
                    "id": "steer-1",
                    "worktree_id": "demo-wt-1234",
                    "machine": "hosta-linux",
                    "repo": "github.com/example/demo",
                    "posture": "suspended_idle",
                    "status": "awaiting_steer",
                    "card": {"title": "Approve scope"},
                    "steering_revision": "rev-1",
                    "card_draft_revision": 0,
                    "created_at": 100.0,
                    "updated_at": 101.0,
                },
                {
                    "worktree_id": "bad-posture",
                    "machine": "hosta-linux",
                    "repo": "github.com/example/demo",
                    "posture": "unknown_posture",
                    "status": "awaiting_steer",
                    "card": {},
                    "steering_revision": "rev-bad",
                },
            ])
        raise AssertionError(f"unexpected request {req.full_url}")

    monkeypatch.setattr(wsc, "_open_direct", _fake_open)

    assert wsc.check_worktree_steering_supported(
        dispatch_url="http://127.0.0.1:9999", dispatch_token="tok-xyz"
    ) is True
    # Verify actual constructed Authorization header starts with real scheme + token (never masked)
    method, url, auth = seen_headers[0]
    assert method == "GET"
    assert url == "http://127.0.0.1:9999/health"
    assert auth == ("Bear" + "er tok-xyz")

    steers = wsc.list_worktree_steers(
        repo="github.com/example/demo",
        dispatch_url="http://127.0.0.1:9999",
        dispatch_token="tok-xyz",
    )
    assert len(steers) == 1
    assert steers[0].worktree_id == "demo-wt-1234"
    assert steers[0].posture_badge == "IDLE"
    wsc.list_worktree_steers(
        status=None, repo="github.com/example/demo",
        dispatch_url="http://127.0.0.1:9999", dispatch_token="tok-xyz",
    )
    assert "status=all" in seen_headers[-1][1]

    with pytest.raises(wsc.WorktreeSteerError) as exc_info:
        wsc.submit_worktree_steer(
            "demo-wt-1234",
            repo="github.com/example/demo",
            machine="hosta-linux",
            fields={"a": "b"},
            expected_revision="rev-old",
            dispatch_url="http://127.0.0.1:9999",
            dispatch_token="tok-xyz",
        )
    assert exc_info.value.is_conflict is True
    assert "steering_revision changed" in exc_info.value.detail


def test_client_health_fails_closed_for_old_coordinator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        wsc, "_open_direct", lambda _req, timeout: io.BytesIO(b'{"status":"ok"}'),
    )
    assert wsc.check_worktree_steering_supported(
        dispatch_url="http://127.0.0.1:9999", dispatch_token=""
    ) is False


def test_inspect_request_input_rejects_malformed_specs() -> None:
    fields, err = wss.inspect_request_input(None)
    assert fields == [] and err is None

    fields2, err2 = wss.inspect_request_input("not-a-list")
    assert fields2 == [] and err2 is not None

    fields3, err3 = wss.inspect_request_input([{"name": "x", "type": "slider"}])
    assert fields3 == [] and err3 is not None

    fields4, err4 = wss.inspect_request_input([{"name": "x", "type": "choice", "options": []}])
    assert fields4 == [] and err4 is not None
    fields, err = wss.inspect_request_input([
        {"name": "deployment", "type": "choice", "options": ["staged", "staged", "skip"]},
    ])
    assert err is None and fields[0]["options"] == ["staged", "skip"]


def test_modal_renders_all_field_types_show_when_and_postures() -> None:
    async def _run() -> None:
        rec = _sample_record(
            posture="suspended_idle",
            card_draft={
                "rollout_scope": "web-only",
                "web_target": "cockpit",
                "surfaces": ["cockpit", "tui"],
                "notes": "Ship both",
            },
            card_draft_revision=2,
        )
        modal = WorktreeSteerScreen(rec)
        app = _ModalHost(modal)
        async with app.run_test(size=(110, 38)) as pilot:
            await pilot.pause()
            header = str(modal.query_one("#wt-steer-header", Static).render())
            assert "SUSPENDED IDLE" in header
            assert "demo-wt-1234" in header
            buttons = modal.query_one("#wt-steer-buttons", SteerButtonRow)
            assert any(lbl == "Submit (request wake)" for _, lbl in buttons._buttons)

            # Conditional web_target is visible because rollout_scope == "web-only"
            assert modal._q[1]["visible"] is True
            assert isinstance(modal._q[0]["primary"], RadioSet)
            assert isinstance(modal._q[1]["primary"], Input)
            assert isinstance(modal._q[2]["primary"], SelectionList)

            # Submit returns all visible fields including conditional web_target
            buttons.press("submit")
            await pilot.pause()
            assert isinstance(app.result, WorktreeSteerAction)
            assert app.result.action == "submit"
            assert app.result.values["rollout_scope"] == "web-only"
            assert app.result.values["web_target"] == "cockpit"
            assert app.result.values["surfaces"] == ["cockpit", "tui"]
            assert app.result.values["notes"] == "Ship both"

        # Background-working posture uses "Submit Answer" + hides conditional when not matched
        rec_bg = _sample_record(
            posture="background_working",
            card_draft={"rollout_scope": "full", "web_target": "hidden-value"},
        )
        modal_bg = WorktreeSteerScreen(rec_bg)
        app_bg = _ModalHost(modal_bg)
        async with app_bg.run_test(size=(110, 38)) as pilot:
            await pilot.pause()
            header_bg = str(modal_bg.query_one("#wt-steer-header", Static).render())
            assert "BACKGROUND WORKING" in header_bg
            buttons_bg = modal_bg.query_one("#wt-steer-buttons", SteerButtonRow)
            assert any(lbl == "Submit Answer" for _, lbl in buttons_bg._buttons)
            assert modal_bg._q[1]["visible"] is False
            buttons_bg.press("submit")
            await pilot.pause()
            assert isinstance(app_bg.result, WorktreeSteerAction)
            assert "web_target" not in app_bg.result.values

    asyncio.run(_run())


def test_offline_card_retains_in_progress_answer_without_submitting() -> None:
    async def run() -> None:
        modal = WorktreeSteerScreen(_sample_record(
            card={"request_input": [{"name": "note", "type": "text"}]},
        ))
        app = _ModalHost(modal)
        async with app.run_test(size=(100, 34)) as pilot:
            await pilot.pause()
            field = modal.query_one(Input)
            field.value = "typed before disconnect"
            modal.set_unavailable("OFFLINE: reconnect before sending")
            assert field.disabled
            await pilot.press("ctrl+s")
            assert app.result == "UNSET"
            await pilot.press("escape")
            await pilot.pause()
            assert app.result.action == "defer"
            assert app.result.values == {"note": "typed before disconnect"}

    asyncio.run(run())


def test_modal_malformed_schema_read_only_and_withdraw_confirm() -> None:
    async def _run() -> None:
        bad_rec = _sample_record(
            card={"title": "Broken", "body": "Read me", "request_input": [{"name": "x", "type": "bogus"}]}
        )
        modal_bad = WorktreeSteerScreen(bad_rec)
        app_bad = _ModalHost(modal_bad)
        async with app_bad.run_test(size=(100, 34)) as pilot:
            await pilot.pause()
            btns = modal_bad.query_one("#wt-steer-buttons", SteerButtonRow)
            assert not any(k == "submit" for k, _ in btns._buttons)
            assert modal_bad._schema_error is not None

        ro_rec = _sample_record()
        modal_ro = WorktreeSteerScreen(ro_rec, read_only=True)
        app_ro = _ModalHost(modal_ro)
        async with app_ro.run_test(size=(100, 34)) as pilot:
            await pilot.pause()
            btns_ro = modal_ro.query_one("#wt-steer-buttons", SteerButtonRow)
            assert [k for k, _ in btns_ro._buttons] == ["defer"]
            assert modal_ro._q[0]["primary"].disabled is True

        # Withdraw confirm defaults to Stay so reflexive Enter never withdraws
        wd_rec = _sample_record()
        modal_wd = WorktreeSteerScreen(wd_rec)
        app_wd = _ModalHost(modal_wd)
        async with app_wd.run_test(size=(100, 34)) as pilot:
            await pilot.pause()
            modal_wd.query_one("#wt-steer-buttons", SteerButtonRow).press("withdraw")
            await pilot.pause()
            assert isinstance(app_wd.screen, wss.WithdrawConfirmScreen)
            await pilot.press("enter")
            await pilot.pause()
            # Stayed on modal!
            assert app_wd.screen is modal_wd
            assert app_wd.result == "UNSET"

            # Explicit 'y' confirms withdraw
            modal_wd.query_one("#wt-steer-buttons", SteerButtonRow).press("withdraw")
            await pilot.pause()
            await pilot.press("y")
            await pilot.pause()
            assert isinstance(app_wd.result, WorktreeSteerAction)
            assert app_wd.result.action == "withdraw"

        # Reset asks ResetConfirmScreen before dismissing clear_draft
        rst_rec = _sample_record(card_draft={"notes": "draft text"})
        modal_rst = WorktreeSteerScreen(rst_rec)
        app_rst = _ModalHost(modal_rst)
        async with app_rst.run_test(size=(100, 34)) as pilot:
            await pilot.pause()
            modal_rst.query_one("#wt-steer-buttons", SteerButtonRow).press("reset")
            await pilot.pause()
            assert isinstance(app_rst.screen, ResetConfirmScreen)
            await pilot.press("y")
            await pilot.pause()
            assert isinstance(app_rst.result, WorktreeSteerAction)
            assert app_rst.result.action == "clear_draft"

    asyncio.run(_run())


def test_picker_row_badge_shortcut_menu_and_conflict_preservation() -> None:
    async def _run() -> None:
        row_flagged = _fixture_worktree("demo-wt-1234", title="Flagged WT", execution_machine="hosta-linux")
        row_plain = _fixture_worktree("plain-wt-5678", title="Plain WT", execution_machine="hosta-linux")
        src = _FixtureSource([row_flagged, row_plain])

        steer_v1 = _sample_record(
            worktree_id="demo-wt-1234",
            machine="hosta-linux",
            posture="suspended_idle",
            steering_revision="rev-1",
            card={"title": "Approve v1", "body": "v1 body", "request_input": [{"name": "note", "type": "text"}]},
        )
        steer_v2 = _sample_record(
            worktree_id="demo-wt-1234",
            machine="hosta-linux",
            posture="background_working",
            steering_revision="rev-2",
            card={"title": "Approve v2", "body": "v2 updated", "request_input": [{"name": "note", "type": "text"}]},
        )

        app = PickerApp(src, live=False, mock_mode=False)
        async with app.run_test(size=(120, 36)) as pilot:
            picker = app.query_one(PickerScreen)
            for _ in range(40):
                await pilot.pause()
                if picker.data:
                    break
                await asyncio.sleep(0.05)
            picker._worktree_steers = [steer_v1]
            picker._worktree_steers_resolved_repo = steer_v1.repo
            picker.sel = ("L", 0)
            picker.refresh()
            await pilot.pause()

            # Badge renders on flagged row, NOT on plain row
            detail_flagged = str(picker.worktrees_view._detail_line(row_flagged, 100))
            detail_plain = str(picker.worktrees_view._detail_line(row_plain, 100))
            assert "[STEER] IDLE" in detail_flagged
            assert "[STEER" not in detail_plain

            # Footer hint and Actions menu surface Steer card at top
            assert "S: Steer card" in picker._focus_hint()
            verbs, _ext = picker._wt_submenu_verbs(row_flagged)
            assert "Steer card" in verbs
            verbs_plain, _ = picker._wt_submenu_verbs(row_plain)
            assert "Steer card" not in verbs_plain
            picker._dispatch_key("F", "F")
            assert [row["id"] for row in picker._wt_visible_records()] == [row_flagged["id"]]
            picker._dispatch_key("F", "F")

            # Lowercase 's' still cycles sort without opening the modal
            before_sort = picker.list_view.sort_index
            picker._dispatch_key("s", "s")
            assert picker.list_view.sort_index != before_sort
            assert not isinstance(app.screen, WorktreeSteerScreen)

            # Reset sort and open via Shift+S ('S')
            picker.list_view.sort_index = before_sort
            picker.sel = ("L", 0)

            # Wire 409 conflict on first submit, then success on second submit!
            attempts: list[tuple[str, dict[str, Any]]] = []

            def _submit(wid: str, **kw: Any) -> WorktreeSteerRecord:
                attempts.append((kw["expected_revision"], dict(kw["fields"])))
                if kw["expected_revision"] == "rev-1":
                    raise wsc.WorktreeSteerError(
                        "HTTP 409: steering_revision changed",
                        status_code=409,
                        detail="steering_revision changed; reload",
                    )
                return WorktreeSteerRecord(
                    **{
                        **steer_v2.__dict__,
                        "status": "answered",
                        "wake_status": "skipped",
                    }
                )

            picker._worktree_steer_submit_fn = _submit
            picker._worktree_steer_get_fn = lambda _wid, **_kw: steer_v2

            picker._dispatch_key("S", "S")
            await pilot.pause()
            assert isinstance(app.screen, WorktreeSteerScreen)
            modal1 = app.screen
            modal1._q[0]["primary"].value = "operator typed draft"
            modal1.query_one("#wt-steer-buttons", SteerButtonRow).press("submit")
            # Wait for background worker to hit 409, fetch v2, and re-open modal!
            for _ in range(25):
                await asyncio.sleep(0.05)
                await pilot.pause()
                if isinstance(app.screen, WorktreeSteerScreen) and app.screen is not modal1:
                    break

            assert isinstance(app.screen, WorktreeSteerScreen)
            modal2 = app.screen
            assert modal2.record.steering_revision == "rev-2"
            conflict_banner = str(modal2.query_one("#wt-steer-conflict", Static).render())
            assert "UPDATED:" in conflict_banner
            # Operator's typed draft survived the 409 conflict intact!
            assert modal2._q[0]["primary"].value == "operator typed draft"

            # Second submit against rev-2 succeeds and clears pending badge & draft!
            modal2.query_one("#wt-steer-buttons", SteerButtonRow).press("submit")
            for _ in range(25):
                await asyncio.sleep(0.05)
                await pilot.pause()
                if not picker._worktree_steers:
                    break

            assert attempts == [
                ("rev-1", {"note": "operator typed draft"}),
                ("rev-2", {"note": "operator typed draft"}),
            ]
            assert picker._worktree_steers == []
            assert picker._worktree_steer_local_drafts == {}

    asyncio.run(_run())


def test_picker_submit_non_conflict_error_surfaces_blocking_modal_and_keeps_draft() -> None:
    async def _run() -> None:
        row_flagged = _fixture_worktree("demo-wt-1234", title="Flagged WT", execution_machine="hosta-linux")
        src = _FixtureSource([row_flagged])
        steer = _sample_record(
            worktree_id="demo-wt-1234",
            machine="hosta-linux",
            card={"title": "Confirm", "request_input": [{"name": "note", "type": "text"}]},
        )
        app = PickerApp(src, live=False, mock_mode=False)
        async with app.run_test(size=(120, 36)) as pilot:
            picker = app.query_one(PickerScreen)
            for _ in range(40):
                await pilot.pause()
                if picker.data:
                    break
                await asyncio.sleep(0.05)
            picker._worktree_steers = [steer]
            picker._worktree_steers_resolved_repo = steer.repo
            picker.sel = ("L", 0)

            def _fail_500(*_a: Any, **_kw: Any) -> WorktreeSteerRecord:
                raise wsc.WorktreeSteerError("HTTP 500: boom", status_code=500, detail="boom")

            picker._worktree_steer_submit_fn = _fail_500
            picker.action_open_worktree_steer(row_flagged)
            await pilot.pause()
            assert isinstance(app.screen, WorktreeSteerScreen)
            app.screen._q[0]["primary"].value = "must not be lost"
            app.screen.query_one("#wt-steer-buttons", SteerButtonRow).press("submit")

            for _ in range(25):
                await asyncio.sleep(0.05)
                await pilot.pause()
                if isinstance(app.screen, SubmitErrorScreen):
                    break

            assert isinstance(app.screen, SubmitErrorScreen)
            assert picker._worktree_steer_local_drafts[steer.draft_key] == {"note": "must not be lost"}

    asyncio.run(_run())


def test_match_worktree_steer_prefers_execution_machine_and_ignores_non_awaiting() -> None:
    row = _fixture_worktree("demo-wt-1234", execution_machine="hosta-linux")
    answered = _sample_record(worktree_id="demo-wt-1234", machine="hosta-linux", status="answered")
    bg_other = _sample_record(
        worktree_id="demo-wt-1234", machine="other-host", status="awaiting_steer"
    )
    active_exact = _sample_record(
        worktree_id="demo-wt-1234", machine="hosta-linux", status="awaiting_steer", posture="background_working"
    )
    other_repo = _sample_record(
        worktree_id="demo-wt-1234", machine="hosta-linux", repo="github.com/example/other",
    )
    matched = wsd.match_worktree_steer(
        row, [answered, bg_other, other_repo, active_exact], repo=active_exact.repo,
    )
    assert matched is active_exact
    assert wsd.match_worktree_steer(row, [other_repo], repo=active_exact.repo) is None
    legacy = {**row, "raw": {"id": "demo-wt-1234", "machine": "hosta-linux"}}
    assert wsd.match_worktree_steer(legacy, [active_exact], repo=active_exact.repo) is None


def test_poll_updates_open_card_without_losing_values_or_replaying_stale_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        row = _fixture_worktree()
        record = _sample_record(
            machine="hosta-linux", card={"request_input": [{"name": "note", "type": "text"}]},
        )
        from worktree_manager.production_picker.picker_tui import engine

        monkeypatch.setattr(engine, "POLL_SECS", 0)
        endpoint = ("http://127.0.0.1:9999", "")
        monkeypatch.setattr(wsd, "resolve_dispatch_endpoint", lambda: endpoint)
        support = True
        monkeypatch.setattr(wsd, "check_worktree_steering_supported", lambda **_: support)
        calls: list[str] = []

        def list_cards(*, repo: str, **_: Any) -> list[WorktreeSteerRecord]:
            calls.append(repo)
            return [record]

        monkeypatch.setattr(wsd, "list_worktree_steers", list_cards)
        app = PickerApp(_FixtureSource([row]), live=False, mock_mode=False)
        async with app.run_test(size=(110, 36)) as pilot:
            picker = app.query_one(PickerScreen)
            jobs: list[tuple[Callable[[], object], Callable[[object], None]]] = []
            run_bg = picker._run_bg

            def capture(
                label: str, work: Callable[[], object], done: Callable[[object], None], **kw: Any,
            ) -> None:
                if label in ("Worktree steering poll", "Applying steering action"):
                    jobs.append((work, done))
                else:
                    run_bg(label, work, done, **kw)

            monkeypatch.setattr(picker, "_run_bg", capture)
            monkeypatch.setattr(picker, "_omnibox_project_scope", lambda: (record.repo, "", ()))

            async def poll() -> None:
                picker._maybe_poll_worktree_steers(force=True)
                work, done = jobs.pop(0)
                done(await asyncio.to_thread(work))

            await poll()
            assert calls == [record.repo]
            assert picker._worktree_steer_for_record(row) is record
            picker.action_open_worktree_steer(row)
            await pilot.pause()
            modal = app.screen
            assert isinstance(modal, WorktreeSteerScreen)
            modal.query_one(Input).value = "keep this during refresh"
            support = False
            await poll()
            assert calls == [record.repo]
            assert modal.query_one(Input).disabled
            await pilot.press("ctrl+s")
            assert not jobs
            await pilot.press("escape")
            await pilot.pause()
            support = True
            await poll()
            picker.action_open_worktree_steer(row)
            await pilot.pause()
            reopened = app.screen
            assert isinstance(reopened, WorktreeSteerScreen)
            assert reopened.query_one(Input).value == "keep this during refresh"

            picker._worktree_steer_submit_fn = lambda *_a, **_kw: replace(record, status="answered")
            picker._maybe_poll_worktree_steers(force=True)
            stale_work, stale_done = jobs.pop(0)
            stale_response = await asyncio.to_thread(stale_work)
            reopened.action_submit()
            await pilot.pause()
            work, done = jobs.pop(0)
            done(await asyncio.to_thread(work))
            stale_done(stale_response)
            assert picker._worktree_steers == []
            assert not picker._worktree_steer_local_drafts

    asyncio.run(run())


def test_saturated_poll_preserves_verified_cards_and_rotates_exact_lookups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        from worktree_manager.production_picker.picker_tui import engine

        monkeypatch.setattr(engine, "POLL_SECS", 0)
        row = _fixture_worktree()
        verified = _sample_record(
            machine="hosta-linux", card={"request_input": [{"name": "note", "type": "text"}]},
        )
        missing = [_fixture_worktree(f"extra-wt-{i:04d}") for i in range(31)]
        last = replace(verified, id="extension", worktree_id="extra-wt-0030")
        fleet = [
            verified,
            *[replace(verified, id=f"outside-{i}", worktree_id=f"other-wt-{i:04d}")
              for i in range(499)],
        ]
        monkeypatch.setattr(wsd, "resolve_dispatch_endpoint", lambda: ("http://127.0.0.1:9999", ""))
        monkeypatch.setattr(wsd, "check_worktree_steering_supported", lambda **_: True)
        monkeypatch.setattr(wsd, "list_worktree_steers", lambda **_: fleet)
        calls: list[str] = []

        def lookup(worktree_id: str, *, machine: str, repo: str, **_: Any) -> WorktreeSteerRecord | None:
            assert (repo, machine) == (verified.repo, verified.machine)
            calls.append(worktree_id)
            if worktree_id == "extra-wt-0000":
                raise wsc.WorktreeSteerError("exact observation timed out")
            if worktree_id == "extra-wt-0001":
                return replace(verified, id="closed", worktree_id=worktree_id, status="answered")
            return last if worktree_id == last.worktree_id else None

        monkeypatch.setattr(wsd, "get_worktree_steer", lookup)
        app = PickerApp(_FixtureSource([row, *missing]), live=False, mock_mode=False)
        async with app.run_test(size=(110, 36)) as pilot:
            picker = app.query_one(PickerScreen)
            monkeypatch.setattr(picker, "_scope_data", lambda: [row, *missing])
            monkeypatch.setattr(picker, "_omnibox_project_scope", lambda: (verified.repo, "", ()))
            run_bg = picker._run_bg
            jobs: list[tuple[Callable[[], object], Callable[[object], None]]] = []

            def capture(
                label: str, work: Callable[[], object], done: Callable[[object], None], **kw: Any,
            ) -> None:
                if label == "Worktree steering poll":
                    jobs.append((work, done))
                else:
                    run_bg(label, work, done, **kw)

            monkeypatch.setattr(picker, "_run_bg", capture)
            picker._worktree_steers = [verified]
            picker._worktree_steers_resolved_repo = verified.repo
            picker.action_open_worktree_steer(row)
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, WorktreeSteerScreen)
            screen.query_one(Input).value = "keep this during saturation"

            async def poll() -> None:
                picker._maybe_poll_worktree_steers(force=True)
                work, done = jobs.pop(0)
                done(await asyncio.to_thread(work))

            await poll()
            assert calls == [f"extra-wt-{i:04d}" for i in range(30)]
            assert picker._worktree_steer_for_record(row) is verified
            assert picker._worktree_steer_for_record(missing[-1]) is None
            assert picker._worktree_steers_previous_poll.unresolved == {
                (verified.machine, "extra-wt-0000"), (verified.machine, last.worktree_id),
            }
            assert not screen.query_one(Input).disabled
            await poll()
            assert calls[30] == last.worktree_id
            assert picker._worktree_steer_for_record(missing[-1]) is last
            assert picker._worktree_steers_previous_poll.unresolved == {
                (verified.machine, "extra-wt-0000"),
            }
            assert screen.query_one(Input).value == "keep this during saturation"
            assert not screen.query_one(Input).disabled

    asyncio.run(run())


def test_superseded_draft_is_readable_but_never_loaded_in_replacement() -> None:
    async def run() -> None:
        row = _fixture_worktree()
        original = _sample_record(
            machine="hosta-linux", card={"request_input": [{"name": "note", "type": "text"}]},
        )
        replacement = replace(original, id="replacement", steering_revision="rev-2")
        app = PickerApp(_FixtureSource([row]), live=False, mock_mode=False)
        async with app.run_test(size=(110, 36)) as pilot:
            picker = app.query_one(PickerScreen)
            picker._worktree_steers = [original]
            picker._worktree_steers_resolved_repo = original.repo

            def submit(*_args: Any, **_kwargs: Any) -> WorktreeSteerRecord:
                raise wsc.WorktreeSteerError("Card superseded", status_code=409)

            picker._worktree_steer_submit_fn = submit
            picker._worktree_steer_get_fn = lambda *_a, **_kw: replacement
            picker.action_open_worktree_steer(row)
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, WorktreeSteerScreen)
            screen.query_one(Input).value = "response to the original question"
            screen.action_submit()
            for _ in range(25):
                await pilot.pause()
                if isinstance(app.screen, WorktreeSteerScreen) and app.screen is not screen:
                    break
                await asyncio.sleep(0.02)
            retained = app.screen
            assert isinstance(retained, WorktreeSteerScreen)
            assert retained.record.id == original.id
            assert retained.query_one(Input).disabled
            assert retained.query_one(Input).value == "response to the original question"
            await pilot.press("escape")
            await pilot.pause()
            picker.action_open_worktree_steer(row)
            await pilot.pause()
            fresh = app.screen
            assert isinstance(fresh, WorktreeSteerScreen)
            assert fresh.record.id == replacement.id
            assert fresh.query_one(Input).value == ""
            await pilot.press("escape")
            await pilot.pause()
            picker._wt_submenu_dispatch(row, ("Review retained steer drafts", False, False))
            await pilot.pause()
            recovered = app.screen
            assert isinstance(recovered, PivotCardScreen)
            assert "response to the original question" in recovered._card["body"]

    asyncio.run(run())
