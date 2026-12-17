"""Unit & headless Textual Pilot tests for the Worktree Manager Omnibox."""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual", reason="textual not installed (optional TUI dep)")

from textual.app import App  # type: ignore[import-not-found]  # noqa: E402
from textual.widgets import Button, Input, Select, Static  # type: ignore[import-not-found]  # noqa: E402

from worktree_manager.production_picker.picker_tui import omnibox_client as oc  # noqa: E402
from worktree_manager.production_picker.picker_tui.engine import (  # noqa: E402
    OmniboxResult,
    OmniboxScreen,
    PickerApp,
    PickerScreen,
)


class _Host(App[None]):  # type: ignore[misc]
    def __init__(self, modal: OmniboxScreen) -> None:
        super().__init__()
        self._modal = modal
        self.result: Any = "UNSET"

    def on_mount(self) -> None:
        self.push_screen(self._modal, self._done)

    def _done(self, result: OmniboxResult | None) -> None:
        self.result = result


def _sample_verdict(
    *,
    action: str = "route-existing",
    outcome: oc.OmniboxOutcome = "route-existing",
    target_id: str | None = "demo-wt-1234",
    candidates: tuple[oc.OmniboxCandidate, ...] = (
        oc.OmniboxCandidate("demo-wt-1234", "1234", 0.91, "Demo Worktree"),
        oc.OmniboxCandidate("other-wt-5678", "5678", 0.06, "Other Worktree"),
    ),
    gate_reasons: tuple[str, ...] = (),
    degraded: bool = False,
) -> oc.OmniboxVerdict:
    return oc.OmniboxVerdict(
        action=action,
        ask_type="route-verbatim",
        omnibox_outcome=outcome,
        target_worktree_id=target_id,
        target_short_id="1234" if target_id else None,
        related_worktree_id=None,
        top_candidates=candidates,
        ask_probability=0.92,
        target_probability=0.91,
        target_margin=0.85,
        gate_reasons=gate_reasons,
        model="microsoft-decision-1-1",
        tier="tier1-choice",
        waves=1,
        latency_ms=251.0,
        degraded=degraded,
    )


def test_omnibox_client_resolves_local_bridge_and_degrades_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_BRIDGE_URL", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_TOKEN", raising=False)

    # 1. Real bridge published active.json (active.port) + auth.yaml format
    bridge_dir = tmp_path / "bridge-cfg"
    bridge_dir.mkdir()
    (bridge_dir / "active.json").write_text(
        json.dumps({"active": {"port": 9912}}), encoding="utf-8"
    )
    (bridge_dir / "auth.yaml").write_text("token: 'secret-tok'\n", encoding="utf-8")

    url, tok = oc.resolve_bridge_endpoint(config_dir=bridge_dir)
    assert url == "http://127.0.0.1:9912"
    assert tok == "secret-tok"

    # 2. Fallback to config.yaml port when active.json is absent
    cfg_dir = tmp_path / "bridge-cfg-yaml"
    cfg_dir.mkdir()
    (cfg_dir / "config.yaml").write_text("port: 9913\n", encoding="utf-8")
    (cfg_dir / "auth.yaml").write_text("token: 'yaml-tok'\n", encoding="utf-8")
    url2, tok2 = oc.resolve_bridge_endpoint(config_dir=cfg_dir)
    assert url2 == "http://127.0.0.1:9913"
    assert tok2 == "yaml-tok"

    # 3. Unsupported action or omnibox_outcome is rejected fail-closed
    bad_action = oc.parse_verdict(
        {
            "action": "future-unknown-action",
            "omnibox_outcome": "route-existing",
            "target_worktree_id": "wt-should-not-trust",
        }
    )
    assert bad_action.degraded is True
    assert bad_action.target_worktree_id is None
    assert "decision_engine_invalid_response" in bad_action.gate_reasons

    bad_outcome = oc.parse_verdict(
        {
            "action": "route-existing",
            "omnibox_outcome": "future-unknown-outcome",
            "target_worktree_id": "wt-should-not-trust",
        }
    )
    assert bad_outcome.degraded is True
    assert bad_outcome.target_worktree_id is None
    assert "decision_engine_invalid_response" in bad_outcome.gate_reasons

    # Unconfigured bridge degrades fail-closed
    unconf = oc.route_prompt("hi", bridge_url="", bridge_token="")
    assert unconf.degraded is True
    assert unconf.action == "steward-direct"
    assert "decision_engine_bridge_unconfigured" in unconf.gate_reasons

    # HTTP 503 degrades fail-closed
    def _fail_503(*_args: Any, **_kwargs: Any) -> Any:
        raise urllib.error.HTTPError(
            "http://127.0.0.1:9912/api/v1/decisions/route",
            503,
            "Service Unavailable",
            hdrs={},  # type: ignore[arg-type]
            fp=None,
        )

    monkeypatch.setattr(oc, "_open_direct", _fail_503)
    v503 = oc.route_prompt("hi", bridge_url=url, bridge_token=tok)
    assert v503.degraded is True
    assert "decision_engine_unavailable" in v503.gate_reasons

    # Happy path verifies bearer header construction and verdict parsing
    seen_auth: list[str] = []

    class _FakeResp:
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(
                {
                    "action": "route-existing",
                    "ask_type": "route-verbatim",
                    "omnibox_outcome": "route-existing",
                    "target_worktree_id": "wt-alpha-4321",
                    "target_short_id": "4321",
                    "top_candidates": [
                        {
                            "worktree_id": "wt-alpha-4321",
                            "short_id": "4321",
                            "probability": 0.88,
                            "title": "Alpha",
                        }
                    ],
                    "ask_probability": 0.90,
                    "target_probability": 0.88,
                    "target_margin": 0.75,
                    "gate_reasons": [],
                    "model": "microsoft-decision-1-1",
                    "tier": "tier1-choice",
                    "waves": 1,
                    "latency_ms": 210.0,
                    "degraded": False,
                }
            ).encode("utf-8")

    def _ok(req: urllib.request.Request, **_kwargs: Any) -> _FakeResp:
        seen_auth.append(req.get_header("Authorization") or "")
        return _FakeResp()

    monkeypatch.setattr(oc, "_open_direct", _ok)
    ok_v = oc.route_prompt("check alpha", bridge_url=url, bridge_token=tok)
    assert ok_v.degraded is False
    assert ok_v.target_worktree_id == "wt-alpha-4321"
    assert seen_auth == ["Bear" + "er " + "secret-tok"]


def test_omnibox_screen_route_override_disambiguate_degraded_and_cancel() -> None:
    async def _run() -> None:
        # 1. Route-existing -> Confirm
        modal = OmniboxScreen(route_fn=lambda _p: _sample_verdict())
        host = _Host(modal)
        async with host.run_test() as pilot:
            modal.query_one("#omnibox-prompt", Input).value = "Check demo build"
            await pilot.press("enter")
            for _ in range(30):
                if modal._verdict is not None:
                    break
                await asyncio.sleep(0.02)
            await pilot.pause()
            assert modal._verdict is not None
            await pilot.press("enter")
            await pilot.pause()
        assert isinstance(host.result, OmniboxResult)
        assert host.result.outcome == "route-existing"
        assert host.result.target_worktree_id == "demo-wt-1234"

        # 2. Top-2 disambiguation -> press 'b' to pick second candidate -> Confirm
        disambig_verdict = _sample_verdict(
            action="disambiguate-top2",
            outcome="route-existing",
            target_id=None,
            candidates=(
                oc.OmniboxCandidate("wt-a-1111", "1111", 0.54, "First"),
                oc.OmniboxCandidate("wt-b-2222", "2222", 0.42, "Second"),
            ),
            gate_reasons=("narrow_target_margin:0.12",),
        )
        modal2 = OmniboxScreen(route_fn=lambda _p: disambig_verdict)
        host2 = _Host(modal2)
        async with host2.run_test() as pilot:
            modal2.query_one("#omnibox-prompt", Input).value = "Update shared header"
            await pilot.press("enter")
            for _ in range(30):
                if modal2._verdict is not None:
                    break
                await asyncio.sleep(0.02)
            await pilot.pause()
            assert modal2.query_one("#omnibox-confirm-btn", Button).disabled is True
            await pilot.press("b")
            await pilot.pause()
            assert modal2.query_one("#omnibox-confirm-btn", Button).disabled is False
            await pilot.press("enter")
            await pilot.pause()
        assert isinstance(host2.result, OmniboxResult)
        assert host2.result.outcome == "route-existing"
        assert host2.result.target_worktree_id == "wt-b-2222"

        # 3. Degraded offline fallback -> press '4' to override to queue-task -> Confirm
        modal3 = OmniboxScreen(
            route_fn=lambda _p: oc.degraded_verdict("decision_engine_unavailable")
        )
        host3 = _Host(modal3)
        async with host3.run_test() as pilot:
            modal3.query_one("#omnibox-prompt", Input).value = "Queue nightly audit"
            await pilot.press("enter")
            for _ in range(30):
                if modal3._verdict is not None:
                    break
                await asyncio.sleep(0.02)
            await pilot.pause()
            rendered = str(modal3.query_one("#omnibox-verdict", Static).render())
            assert "manual mode" in rendered
            await pilot.press("4")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
        assert isinstance(host3.result, OmniboxResult)
        assert host3.result.outcome == "queue-task"

        # 4. Esc cancels cleanly with None, even while a slow worker is in flight
        release = threading.Event()

        def _slow_route(_p: str) -> oc.OmniboxVerdict:
            release.wait(timeout=2.0)
            return _sample_verdict()

        modal4 = OmniboxScreen(route_fn=_slow_route)
        host4 = _Host(modal4)
        async with host4.run_test() as pilot:
            modal4.query_one("#omnibox-prompt", Input).value = "Cancel me"
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
        release.set()
        assert host4.result is None

    asyncio.run(_run())


def test_omnibox_invalidation_disambig_guard_offline_route_coalescing_and_picker_dispatch() -> None:
    async def _run() -> None:
        # 1. Editing prompt after verdict invalidates classification and disables Confirm
        modal_inv = OmniboxScreen(route_fn=lambda _p: _sample_verdict())
        host_inv = _Host(modal_inv)
        async with host_inv.run_test() as pilot:
            inp = modal_inv.query_one("#omnibox-prompt", Input)
            inp.value = "Original prompt"
            await pilot.press("enter")
            for _ in range(30):
                if modal_inv._verdict is not None:
                    break
                await asyncio.sleep(0.02)
            await pilot.pause()
            assert modal_inv.query_one("#omnibox-confirm-btn", Button).disabled is False
            inp.value = "Edited prompt text"
            await pilot.pause()
            assert modal_inv._verdict is None
            assert modal_inv.query_one("#omnibox-confirm-btn", Button).disabled is True
            await pilot.press("escape")
            await pilot.pause()

        # 2. disambiguate-top2 with create-worktree outcome keeps Confirm disabled until resolved
        ambig_create = _sample_verdict(
            action="disambiguate-top2",
            outcome="create-worktree",
            target_id=None,
            candidates=(
                oc.OmniboxCandidate("wt-x-1111", "1111", 0.55, "Alpha"),
                oc.OmniboxCandidate("wt-y-2222", "2222", 0.40, "Beta"),
            ),
            gate_reasons=("duplicate_spawn_guard:1111=0.55",),
        )
        modal_amb = OmniboxScreen(route_fn=lambda _p: ambig_create)
        host_amb = _Host(modal_amb)
        async with host_amb.run_test() as pilot:
            modal_amb.query_one("#omnibox-prompt", Input).value = "Build alpha feature"
            await pilot.press("enter")
            for _ in range(30):
                if modal_amb._verdict is not None:
                    break
                await asyncio.sleep(0.02)
            await pilot.pause()
            assert modal_amb.query_one("#omnibox-confirm-btn", Button).disabled is True
            # Explicit override '1' resolves disambiguation and enables Confirm
            await pilot.press("1")
            await pilot.pause()
            assert modal_amb.query_one("#omnibox-confirm-btn", Button).disabled is False
            await pilot.press("enter")
            await pilot.pause()
        assert isinstance(host_amb.result, OmniboxResult)
        assert host_amb.result.outcome == "create-worktree"

        # 3. Offline degraded mode -> press '2' -> choose target from manual Select -> Confirm
        modal_off = OmniboxScreen(
            route_fn=lambda _p: oc.degraded_verdict("decision_engine_unavailable"),
            worktrees=[("wt-manual-9999", "Manual Target WT")],
        )
        host_off = _Host(modal_off)
        async with host_off.run_test() as pilot:
            modal_off.query_one("#omnibox-prompt", Input).value = "Send offline prompt"
            await pilot.press("enter")
            for _ in range(30):
                if modal_off._verdict is not None:
                    break
                await asyncio.sleep(0.02)
            await pilot.pause()
            await pilot.press("2")
            await pilot.pause()
            sel = modal_off.query_one("#omnibox-target-select", Select)
            assert sel.display is True
            assert modal_off.query_one("#omnibox-confirm-btn", Button).disabled is True
            sel.value = "wt-manual-9999"
            await pilot.pause()
            assert modal_off.query_one("#omnibox-confirm-btn", Button).disabled is False
            modal_off.query_one("#omnibox-confirm-btn", Button).press()
            await pilot.pause()
        assert isinstance(host_off.result, OmniboxResult)
        assert host_off.result.outcome == "route-existing"
        assert host_off.result.target_worktree_id == "wt-manual-9999"

        # 4. Concurrent duplicate submissions stay bounded to 1 active worker
        active_calls = 0
        max_concurrent = 0
        entered = threading.Event()
        unblock = threading.Event()

        def _guarded_route(_p: str) -> oc.OmniboxVerdict:
            nonlocal active_calls, max_concurrent
            active_calls += 1
            max_concurrent = max(max_concurrent, active_calls)
            entered.set()
            unblock.wait(timeout=2.0)
            active_calls -= 1
            return _sample_verdict()

        modal_conc = OmniboxScreen(route_fn=_guarded_route)
        host_conc = _Host(modal_conc)
        async with host_conc.run_test() as pilot:
            inp = modal_conc.query_one("#omnibox-prompt", Input)
            inp.value = "Same prompt"
            await pilot.press("enter")
            assert await asyncio.to_thread(entered.wait, 2.0)
            await pilot.pause()
            assert modal_conc.query_one("#omnibox-route-btn", Button).disabled is True
            await pilot.press("enter")
            await pilot.press("enter")
            unblock.set()
            for _ in range(30):
                if modal_conc._verdict is not None:
                    break
                await asyncio.sleep(0.02)
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
        assert max_concurrent == 1

        # 5. Real PickerApp: Ctrl+P opens OmniboxScreen (not CommandPalette) and
        #    confirming dispatches into real Picker workflows (create, route, queue).
        class _FakeSource:
            LOCAL = ("Local", "WSL")
            LOCAL_LABEL = "Local"

            def machines(self) -> list[tuple[str, str]]:
                return [("Local", "WSL")]

            def load(self) -> list[dict[str, Any]]:
                return [
                    {
                        "raw": {"id": "demo-wt-1234", "status": "active", "title": "Demo WT"},
                        "id4": "1234",
                        "machine": "Local",
                        "env": "WSL",
                        "title": "Demo WT",
                        "state": "active",
                        "age": "1m",
                        "used": "1m",
                        "sess": "idle",
                        "sess_turns": "1",
                        "claims_summary": "",
                        "mux_live": False,
                        "source_kind": "machine-ssh",
                    }
                ]

            def bucket(
                self, rows: list[dict[str, Any]]
            ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
                return (rows, [], [])

            def for_machine(
                self, rows: list[dict[str, Any]], _m: str, _e: str
            ) -> list[dict[str, Any]]:
                return rows

            def is_local(self, _m: str, _e: str) -> bool:
                return True

        app = PickerApp(_FakeSource(), live=False, mock_mode=True)
        async with app.run_test() as pilot:
            await pilot.pause()
            picker = app.query_one(PickerScreen)
            picker.data = _FakeSource().load()
            picker._omnibox_route_fn = lambda _p: _sample_verdict()
            await pilot.press("ctrl+p")
            await pilot.pause()
            assert isinstance(app.screen, OmniboxScreen)
            app.screen.query_one("#omnibox-prompt", Input).value = "Check demo"
            await pilot.press("enter")
            for _ in range(30):
                if isinstance(app.screen, OmniboxScreen) and app.screen._verdict is not None:
                    break
                await asyncio.sleep(0.02)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
        assert isinstance(app.result, dict)
        assert app.result["action"] == "resume"
        assert app.result["worktree_id"] == "demo-wt-1234"
        assert app.result["options"]["seed_prompt"] == "Check demo"

        # 5b. PickerApp create-worktree (with is_local), queue-task (bg + dedup_key),
        #     admission checks, review-mode refusal, and steward fallback without exit.
        queued_calls: list[tuple[str, str, str]] = []
        queue_entered = threading.Event()
        queue_release = threading.Event()
        should_fail = [True]

        def _fake_queue(
            prompt_text: str, *, repo: str, dedup_key: str | None = None
        ) -> dict[str, str]:
            queued_calls.append((prompt_text, repo, dedup_key or ""))
            queue_entered.set()
            queue_release.wait(timeout=2.0)
            if should_fail[0]:
                raise TimeoutError("coordinator timed out")
            return {"id": "task-99"}

        app_ops = PickerApp(_FakeSource(), live=False, mock_mode=True)
        async with app_ops.run_test() as pilot:
            await pilot.pause()
            picker = app_ops.query_one(PickerScreen)
            picker._omnibox_repo = "demo-repo"
            picker.data = [
                *_FakeSource().load(),
                {
                    "raw": {"id": "ro-wt-7777", "status": "active", "title": "ReadOnly"},
                    "id4": "7777",
                    "machine": "Local",
                    "env": "WSL",
                    "title": "ReadOnly",
                    "mux_live": False,
                    "source_kind": "provider-readonly",
                },
                {
                    "raw": {"id": "child-wt-8888", "status": "active", "title": "ManagedChild"},
                    "id4": "8888",
                    "machine": "Local",
                    "env": "WSL",
                    "title": "ManagedChild",
                    "mux_live": False,
                    "managed_child": True,
                    "source_kind": "machine-ssh",
                },
            ]

            # Admission checks refuse read-only, stopped managed-child, and live mux_live rows
            # while retaining _omnibox_last_prompt for reopening Ctrl+P
            picker.data.append(
                {
                    "raw": {"id": "live-wt-6666", "status": "active", "title": "Fix steward tests"},
                    "id4": "6666",
                    "machine": "Local",
                    "env": "WSL",
                    "title": "Fix steward tests",
                    "mux_live": True,
                    "source_kind": "machine-ssh",
                }
            )
            picker._handle_omnibox_result(
                OmniboxResult("route-existing", "Draft RO", "ro-wt-7777", None)
            )
            assert getattr(picker, "_omnibox_last_prompt", "") == "Draft RO"
            picker._handle_omnibox_result(
                OmniboxResult("route-existing", "Draft Child", "child-wt-8888", None)
            )
            assert getattr(picker, "_omnibox_last_prompt", "") == "Draft Child"
            picker._handle_omnibox_result(
                OmniboxResult("route-existing", "Draft Live", "live-wt-6666", None)
            )
            assert getattr(picker, "_omnibox_last_prompt", "") == "Draft Live"
            assert app_ops.result is None

            # Steward NEVER selects an ordinary worktree titled "Fix steward tests"
            # without explicit role/identity; retains prompt and does NOT exit
            picker._handle_omnibox_result(
                OmniboxResult("steward-answer", "What is the fleet status?", None, None)
            )
            assert app_ops.result is None
            assert getattr(picker, "_omnibox_last_prompt", "") == "What is the fleet status?"

            # Queue runs in background (UI remains responsive) and retains dedup_key on retry
            picker._handle_omnibox_result(
                OmniboxResult("queue-task", "Nightly audit", None, None),
                queue_fn=_fake_queue,
            )
            assert await asyncio.to_thread(queue_entered.wait, 2.0)
            await pilot.pause()  # proves event loop is responsive while blocked
            queue_release.set()
            for _ in range(30):
                if ("demo-repo", "Nightly audit") not in getattr(
                    picker, "_omnibox_inflight_slots", {}
                ):
                    break
                await asyncio.sleep(0.02)
            assert getattr(picker, "_omnibox_last_prompt", "") == "Nightly audit"
            assert len(queued_calls) == 1
            first_dedup = queued_calls[0][2]
            assert first_dedup != ""
            assert queued_calls[0][1] == "demo-repo"

            # Retry reuses the exact same dedup_key and clears it on success
            should_fail[0] = False
            picker._handle_omnibox_result(
                OmniboxResult("queue-task", "Nightly audit", None, None),
                queue_fn=_fake_queue,
            )
            for _ in range(30):
                if len(queued_calls) >= 2 and getattr(picker, "_omnibox_last_prompt", "") == "":
                    break
                await asyncio.sleep(0.02)
            assert len(queued_calls) == 2
            assert queued_calls[1][2] == first_dedup

            # Create-worktree resolves is_local=False for a remote machine target
            picker.src.is_local = lambda _m, _e: False
            picker._handle_omnibox_result(
                OmniboxResult("create-worktree", "Spin up remote worker", None, None)
            )
            await pilot.pause()
        assert isinstance(app_ops.result, dict)
        assert app_ops.result["action"] == "new"
        assert app_ops.result["is_local"] is False
        assert app_ops.result["options"]["seed_prompt"] == "Spin up remote worker"

    asyncio.run(_run())


def test_dispatch_endpoint_discovery_repo_lane_and_review_mode_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import picker_review

    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_ENDPOINT", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_INSTALL_DIR", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_ROUTING_DIR", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_RUN_DIR", raising=False)

    # 1. Selected install/routing dir takes precedence over legacy dir
    legacy_dir = tmp_path / "legacy-dispatch"
    legacy_dir.mkdir()
    (legacy_dir / "active.json").write_text(
        json.dumps({"active": {"port": 11111}}), encoding="utf-8"
    )
    (legacy_dir / "auth.yaml").write_text("token: 'legacy-tok'\n", encoding="utf-8")

    selected_dir = tmp_path / "selected-dispatch"
    selected_dir.mkdir()
    (selected_dir / "active.json").write_text(
        json.dumps({"active": {"port": 19847}}), encoding="utf-8"
    )
    (selected_dir / "auth.yaml").write_text("token: 'disp-tok'\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(selected_dir))
    durl, dtok = oc.resolve_dispatch_endpoint(config_dir=legacy_dir)
    assert durl == "http://127.0.0.1:19847"
    assert dtok == "disp-tok"

    # 2. Provider-shaped <install_root>/run/endpoint.json (bare TCP host:port) + env spec
    ep_dir = tmp_path / "dispatch-ep"
    (ep_dir / "run").mkdir(parents=True)
    (ep_dir / "run" / "endpoint.json").write_text(
        json.dumps({"transport": "tcp", "endpoint": "127.0.0.1:19848"}),
        encoding="utf-8",
    )
    (ep_dir / "token").write_text("file-tok\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(ep_dir))
    durl2, dtok2 = oc.resolve_dispatch_endpoint()
    assert durl2 == "http://127.0.0.1:19848"
    assert dtok2 == "file-tok"

    monkeypatch.setenv("AGENT_DISPATCH_ENDPOINT", "tcp:127.0.0.1:19850")
    durl3, _ = oc.resolve_dispatch_endpoint()
    assert durl3 == "http://127.0.0.1:19850"
    monkeypatch.delenv("AGENT_DISPATCH_ENDPOINT", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_INSTALL_DIR", raising=False)

    # 3. queue_dispatch_task rejects missing repo lane and sends repo + dedup_key
    with pytest.raises(ValueError, match="repo"):
        oc.queue_dispatch_task("Need repo", repo="", dispatch_url=durl, dispatch_token=dtok)

    posted: list[dict[str, Any]] = []

    class _FakeDispResp:
        def __enter__(self) -> _FakeDispResp:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps({"id": "task-77", "status": "queued"}).encode("utf-8")

    def _capture_post(req: urllib.request.Request, **_kw: Any) -> _FakeDispResp:
        raw = req.data or b"{}"
        assert isinstance(raw, bytes)
        posted.append(json.loads(raw.decode("utf-8")))
        return _FakeDispResp()

    monkeypatch.setattr(oc, "_open_direct", _capture_post)
    res = oc.queue_dispatch_task(
        "Check logs",
        repo="my-repo",
        dedup_key="dk-123",
        dispatch_url=durl,
        dispatch_token=dtok,
    )
    assert res["id"] == "task-77"
    assert posted[0]["repo"] == "my-repo"
    assert posted[0]["dedup_key"] == "dk-123"

    # 4. Read-only review mode refuses Queue before queue_fn is ever invoked
    from worktree_manager.production_picker.picker_tui.omnibox_dispatch import (
        PickerScreenOmniboxMixin,
    )

    called: list[bool] = []
    notices: list[str] = []

    class _DummyPicker(PickerScreenOmniboxMixin):
        _omnibox_repo = "my-repo"

        def notify(self, msg: str, **_kw: Any) -> None:
            notices.append(msg)

    monkeypatch.setattr(picker_review, "refuse", lambda _p: True)
    dummy = _DummyPicker()
    dummy._handle_omnibox_result(
        OmniboxResult("queue-task", "Should not run", None, None),
        queue_fn=lambda *_a, **_kw: (called.append(True) or {"id": "nope"}),  # type: ignore[func-returns-value]
    )
    assert called == []
    assert len(notices) == 1

    # 5. Focused Cancel button + Enter cancels (does NOT submit) even with confirmable verdict,
    #    and read-only review mode keeps OmniboxScreen offline without calling live bridge.
    async def _run_cancel_and_review() -> None:
        modal = OmniboxScreen(route_fn=lambda _p: _sample_verdict())
        host = _Host(modal)
        async with host.run_test() as pilot:
            modal.query_one("#omnibox-prompt", Input).value = "Do not submit"
            await pilot.press("enter")
            for _ in range(30):
                if modal._verdict is not None:
                    break
                await asyncio.sleep(0.02)
            await pilot.pause()
            assert modal.query_one("#omnibox-confirm-btn", Button).disabled is False
            modal.query_one("#omnibox-cancel-btn", Button).focus()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
        assert host.result is None

        # Read-only review mode in PickerApp forces offline classification (no live bridge POST)
        bridge_posts: list[str] = []
        monkeypatch.setattr(
            oc,
            "_open_direct",
            lambda req, **_kw: bridge_posts.append(str(req.full_url)),
        )
        monkeypatch.setattr(
            urllib.request.OpenerDirector,
            "open",
            lambda _self, req, *_a, **_kw: bridge_posts.append(str(getattr(req, "full_url", req))),
        )
        monkeypatch.setattr(picker_review, "active", lambda: True)
        from types import SimpleNamespace

        monkeypatch.setattr(
            picker_review, "current", lambda: SimpleNamespace(candidate="cand-1")
        )

        class _RoSource:
            LOCAL = ("Local", "WSL")
            LOCAL_LABEL = "Local"

            def machines(self) -> list[tuple[str, str]]:
                return [("Local", "WSL")]

            def load(self) -> list[dict[str, Any]]:
                return []

            def bucket(
                self, rows: list[dict[str, Any]]
            ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
                return (rows, [], [])

            def for_machine(
                self, rows: list[dict[str, Any]], _m: str, _e: str
            ) -> list[dict[str, Any]]:
                return rows

            def is_local(self, _m: str, _e: str) -> bool:
                return True

        ro_app = PickerApp(_RoSource(), live=False, mock_mode=True)
        async with ro_app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("ctrl+p")
            await pilot.pause()
            assert isinstance(ro_app.screen, OmniboxScreen)
            ro_app.screen.query_one("#omnibox-prompt", Input).value = "Review probe"
            await pilot.press("enter")
            for _ in range(30):
                if isinstance(ro_app.screen, OmniboxScreen) and ro_app.screen._verdict is not None:
                    break
                await asyncio.sleep(0.02)
            await pilot.pause()
            assert isinstance(ro_app.screen, OmniboxScreen)
            assert ro_app.screen._verdict is not None
            assert "read_only_review_mode" in ro_app.screen._verdict.gate_reasons
            await pilot.press("escape")
            await pilot.pause()
        assert bridge_posts == []

        # 6. Production-shaped charter dict & WORKTREE_MANAGER_STEWARD_WORKTREE_ID route Steward
        monkeypatch.setattr(picker_review, "active", lambda: False)
        monkeypatch.setattr(picker_review, "refuse", lambda _p: False)
        steward_app = PickerApp(_RoSource(), live=False, mock_mode=True)
        async with steward_app.run_test() as pilot:
            await pilot.pause()
            spicker = steward_app.query_one(PickerScreen)
            spicker.data = [
                {
                    "raw": {
                        "id": "steward-wt-6408",
                        "status": "active",
                        "title": "Coordinator",
                        "charter": {
                            "charter_kind": "standing",
                            "effort_ref": "fleet-steward",
                        },
                    },
                    "id4": "6408",
                    "machine": "Local",
                    "env": "WSL",
                    "title": "Coordinator",
                    "mux_live": False,
                    "source_kind": "machine-ssh",
                }
            ]
            spicker._handle_omnibox_result(
                OmniboxResult("steward-answer", "Fleet health summary", None, None)
            )
            await pilot.pause()
        assert isinstance(steward_app.result, dict)
        assert steward_app.result["action"] == "resume"
        assert steward_app.result["worktree_id"] == "steward-wt-6408"
        assert steward_app.result["options"]["seed_prompt"] == "Fleet health summary"

    asyncio.run(_run_cancel_and_review())


def test_omnibox_footprint_bind_repo_lane_decide_and_draft_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager.production_picker import context as picker_context
    from worktree_manager.production_picker.picker_tui.omnibox_dispatch import (
        PickerScreenOmniboxMixin,
        resolve_project_repo_lane,
    )

    for var in (
        "AGENT_DISPATCH_URL",
        "AGENT_DISPATCH_TOKEN",
        "AGENT_DISPATCH_ENDPOINT",
        "AGENT_DISPATCH_INSTALL_DIR",
        "AGENT_DISPATCH_ROUTING_DIR",
        "AGENT_DISPATCH_RUN_DIR",
        "COPILOT_EXTENSIONS_CONTEXT",
        "AGENT_HOME",
    ):
        monkeypatch.delenv(var, raising=False)

    # 1. Without Dispatch env overrides, follow Manager's selected application
    #    footprint (~/.copilot-extensions/apps/agent-dispatch) before ~/.agent-dispatch.
    fake_home = tmp_path / "home"
    legacy_dir = fake_home / ".agent-dispatch"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "active.json").write_text(
        json.dumps({"active": {"bind": "127.0.0.1", "port": 11111}}), encoding="utf-8"
    )
    (legacy_dir / "token").write_text("legacy-tok\n", encoding="utf-8")

    suite_dir = fake_home / ".copilot-extensions"
    app_dir = suite_dir / "apps" / "agent-dispatch"
    app_dir.mkdir(parents=True)
    (suite_dir / "install-footprint").write_text("new\n", encoding="utf-8")
    (app_dir / "active.json").write_text(
        json.dumps({"active": {"bind": "127.0.0.2", "port": 19901}}), encoding="utf-8"
    )
    (app_dir / "token").write_text("app-tok\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    url_fp, tok_fp = oc.resolve_dispatch_endpoint()
    assert url_fp == "http://127.0.0.2:19901"
    assert tok_fp == "app-tok"

    # Removing install-footprint falls back to legacy ~/.agent-dispatch
    (suite_dir / "install-footprint").unlink()
    url_leg, tok_leg = oc.resolve_dispatch_endpoint()
    assert url_leg == "http://127.0.0.1:11111"
    assert tok_leg == "legacy-tok"

    # 2. active.json bind normalization matches zdd.routing.Endpoint.base_url
    bind_cases = [
        ("127.0.0.2", 19847, "http://127.0.0.2:19847"),
        ("0.0.0.0", 19847, "http://127.0.0.1:19847"),
        ("::", 19847, "http://[::1]:19847"),
        ("::1", 19847, "http://[::1]:19847"),
        ("fd00::5", 19847, "http://[fd00::5]:19847"),
    ]
    for idx, (bind, port, expected) in enumerate(bind_cases):
        bdir = tmp_path / f"bind-{idx}"
        bdir.mkdir()
        (bdir / "active.json").write_text(
            json.dumps({"active": {"bind": bind, "port": port}}), encoding="utf-8"
        )
        got_url, _ = oc.resolve_dispatch_endpoint(config_dir=bdir)
        assert got_url == expected

    # 3. Canonical repository lane resolution when project name differs from repo lane
    reg_dir = fake_home / ".agent-worktrees"
    reg_dir.mkdir(parents=True)
    (reg_dir / "projects.yaml").write_text(
        "projects:\n  my-custom-project:\n    repo_name: upstream-slug\n",
        encoding="utf-8",
    )
    (reg_dir / "repos.yaml").write_text(
        "repos:\n  upstream-slug:\n    remote: git@github.com:AcmeOrg/RealRepo.git\n",
        encoding="utf-8",
    )
    assert resolve_project_repo_lane("my-custom-project", home_dir=fake_home) == (
        "github.com/AcmeOrg/RealRepo"
    )

    # End-to-end Queue dispatch resolves canonical lane off-thread using context.project()
    picker_context.set_project("my-custom-project")
    try:
        posted_lanes: list[tuple[str, str, str, int]] = []
        ui_tid = threading.get_ident()

        class _LanePicker(PickerScreenOmniboxMixin):
            def __init__(self) -> None:
                self.notices: list[str] = []
                self.pending_callbacks: list[tuple[Any, Any]] = []

            def notify(self, msg: str, **_kw: Any) -> None:
                self.notices.append(msg)

            def _run_bg(self, _label: str, work: Any, done: Any, **_kw: Any) -> None:
                box: list[Any] = []

                def _runner() -> None:
                    box.append(work())

                t = threading.Thread(target=_runner)
                t.start()
                t.join(timeout=2.0)
                done(box[0])

        lp = _LanePicker()

        def _capture_lane(
            prompt_text: str, *, repo: str, dedup_key: str | None = None
        ) -> dict[str, str]:
            posted_lanes.append((prompt_text, repo, dedup_key or "", threading.get_ident()))
            return {"id": "task-lane-1"}

        lp._handle_omnibox_result(
            OmniboxResult("queue-task", "Run nightly sync", None, None),
            queue_fn=_capture_lane,
        )
        assert len(posted_lanes) == 1
        assert posted_lanes[0][1] == "github.com/AcmeOrg/RealRepo"
        assert posted_lanes[0][3] != ui_tid
    finally:
        picker_context.reset()

    # 4. _decide returning truthy without exiting (async confirm_before_effect)
    #    retains _omnibox_last_prompt across create, route, and steward outcomes.
    class _AsyncDecidePicker(PickerScreenOmniboxMixin):
        def __init__(self) -> None:
            self.decisions: list[dict[str, Any]] = []
            self.data: list[dict[str, Any]] = [
                {
                    "raw": {"id": "wt-1", "status": "active", "role": "steward"},
                    "id4": "wt-1",
                    "machine": "Local",
                    "env": "WSL",
                    "title": "Steward",
                    "mux_live": False,
                    "source_kind": "machine-ssh",
                }
            ]

            class _Src:
                def is_local(self, _m: str, _e: str) -> bool:
                    return True

            self.src = _Src()

        def create_target(self) -> tuple[str, str]:
            return ("Local", "WSL")

        def _find_internal_worktree(self, wid: str | None) -> tuple[dict[str, Any] | None, str]:
            for row in self.data:
                if (row.get("raw") or {}).get("id") == wid:
                    return row, ""
            return None, "missing"

        def _resume_decision(self, rec: dict[str, Any], *, seed_prompt: str = "") -> dict[str, Any]:
            return {"action": "resume", "worktree_id": rec["raw"]["id"], "seed_prompt": seed_prompt}

        def _decide(self, decision: dict[str, Any], *, surface: str = "picker-action") -> bool:
            self.decisions.append({**decision, "surface": surface})
            return True

        def notify(self, _msg: str, **_kw: Any) -> None:
            return None

    adp = _AsyncDecidePicker()
    adp._handle_omnibox_result(OmniboxResult("create-worktree", "Keep create draft", None, None))
    assert getattr(adp, "_omnibox_last_prompt", "") == "Keep create draft"
    adp._handle_omnibox_result(OmniboxResult("route-existing", "Keep route draft", "wt-1", None))
    assert getattr(adp, "_omnibox_last_prompt", "") == "Keep route draft"
    adp._handle_omnibox_result(OmniboxResult("steward-answer", "Keep steward draft", None, None))
    assert getattr(adp, "_omnibox_last_prompt", "") == "Keep steward draft"

    # 5. Monotonic _omnibox_draft_gen prevents stale async Queue callbacks (both
    #    success and failure) from clobbering a newer draft while still settling
    #    their own dedup_key slots.
    class _StagedBgPicker(PickerScreenOmniboxMixin):
        _omnibox_repo = "github.com/AcmeOrg/RealRepo"

        def __init__(self) -> None:
            self.jobs: list[tuple[Any, Any]] = []
            self.notices: list[str] = []

        def notify(self, msg: str, **_kw: Any) -> None:
            self.notices.append(msg)

        def _run_bg(self, _label: str, work: Any, done: Any, **_kw: Any) -> None:
            self.jobs.append((work, done))

    sbp = _StagedBgPicker()
    # Stale success race: Queue A starts, newer Queue B supersedes draft, then A succeeds
    sbp._handle_omnibox_result(
        OmniboxResult("queue-task", "Task A", None, None),
        queue_fn=lambda *_a, **_kw: {"id": "task-a"},
    )
    assert len(sbp._omnibox_pending_dedup) == 1  # type: ignore[attr-defined]
    sbp._handle_omnibox_result(
        OmniboxResult("queue-task", "Task B", None, None),
        queue_fn=lambda *_a, **_kw: {"id": "task-b"},
    )
    assert getattr(sbp, "_omnibox_last_prompt", "") == "Task B"
    work_a, done_a = sbp.jobs[0]
    done_a(work_a())
    assert ("github.com/AcmeOrg/RealRepo", "Task A") not in sbp._omnibox_pending_dedup  # type: ignore[attr-defined]
    assert getattr(sbp, "_omnibox_last_prompt", "") == "Task B"

    # Stale failure race: Queue C fails after newer draft D took over -> D preserved, C dedup kept
    def _fail_c(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise TimeoutError("boom")

    sbp._handle_omnibox_result(
        OmniboxResult("queue-task", "Task C", None, None),
        queue_fn=_fail_c,
    )
    sbp._handle_omnibox_result(
        OmniboxResult("steward-answer", "Newer Draft D", None, None),
    )
    assert getattr(sbp, "_omnibox_last_prompt", "") == "Newer Draft D"
    work_c, done_c = sbp.jobs[2]
    done_c(work_c())
    assert ("github.com/AcmeOrg/RealRepo", "Task C") in sbp._omnibox_pending_dedup  # type: ignore[attr-defined]
    assert getattr(sbp, "_omnibox_last_prompt", "") == "Newer Draft D"

    # 6. Same-slot coalescing, timeout retry key preservation, and delayed-older-success
    #    ownership fencing so a stale callback never deletes a newer submission's key.
    slot_picker = _StagedBgPicker()
    slot_key = ("github.com/AcmeOrg/RealRepo", "Same Prompt")
    seen_keys: list[str] = []

    def _record_and_fail(*_a: Any, **kw: Any) -> dict[str, Any]:
        seen_keys.append(str(kw.get("dedup_key") or ""))
        raise TimeoutError("timed out")

    def _record_and_ok(*_a: Any, **kw: Any) -> dict[str, Any]:
        seen_keys.append(str(kw.get("dedup_key") or ""))
        return {"id": "task-same-ok"}

    # Overlapping second submission for the same slot is coalesced (no duplicate job)
    slot_picker._handle_omnibox_result(
        OmniboxResult("queue-task", "Same Prompt", None, None),
        queue_fn=_record_and_fail,
    )
    assert len(slot_picker.jobs) == 1
    first_key = slot_picker._omnibox_pending_dedup[slot_key]  # type: ignore[attr-defined]
    slot_picker._handle_omnibox_result(
        OmniboxResult("queue-task", "Same Prompt", None, None),
        queue_fn=_record_and_ok,
    )
    assert len(slot_picker.jobs) == 1
    assert any("already in flight" in msg.lower() for msg in slot_picker.notices)

    # First submission times out -> in-flight lock clears, retry key retained
    w1, d1 = slot_picker.jobs[0]
    d1(w1())
    assert slot_key not in slot_picker._omnibox_inflight_slots  # type: ignore[attr-defined]
    assert slot_picker._omnibox_pending_dedup[slot_key] == first_key  # type: ignore[attr-defined]

    # Retry reuses first_key; succeed and retire first_key
    slot_picker._handle_omnibox_result(
        OmniboxResult("queue-task", "Same Prompt", None, None),
        queue_fn=_record_and_ok,
    )
    assert len(slot_picker.jobs) == 2
    w2, d2 = slot_picker.jobs[1]
    res2 = w2()
    assert seen_keys == [first_key, first_key]
    d2(res2)
    assert slot_key not in slot_picker._omnibox_pending_dedup  # type: ignore[attr-defined]
    assert getattr(slot_picker, "_omnibox_last_prompt", "") == ""

    # Delayed older success callback cannot delete a newer submission's key or lock
    slot_picker._handle_omnibox_result(
        OmniboxResult("queue-task", "Same Prompt", None, None),
        queue_fn=_record_and_ok,
    )
    newer_key = slot_picker._omnibox_pending_dedup[slot_key]  # type: ignore[attr-defined]
    assert newer_key != first_key
    # Replay older callback d2 after newer submission owns slot_key
    d2(res2)
    assert slot_picker._omnibox_pending_dedup.get(slot_key) == newer_key  # type: ignore[attr-defined]
    assert slot_key in slot_picker._omnibox_inflight_slots  # type: ignore[attr-defined]
    assert getattr(slot_picker, "_omnibox_last_prompt", "") == "Same Prompt"
    # Newer submission times out -> newer_key still intact for retry
    w3, d3 = slot_picker.jobs[2]
    d3((None, "timed out"))
    assert slot_picker._omnibox_pending_dedup.get(slot_key) == newer_key  # type: ignore[attr-defined]
    assert slot_key not in slot_picker._omnibox_inflight_slots  # type: ignore[attr-defined]

    # 7. A -> B -> A coalescing keeps _omnibox_draft_gen strictly monotonic so B's
    #    completion (success or failure) never clears or overwrites A's retained draft.
    for b_outcome in (({"id": "task-b-ok"}, None), (None, "b timed out")):
        aba_picker = _StagedBgPicker()
        aba_picker._handle_omnibox_result(
            OmniboxResult("queue-task", "Prompt A", None, None),
            queue_fn=_record_and_ok,
        )
        aba_picker._handle_omnibox_result(
            OmniboxResult("queue-task", "Prompt B", None, None),
            queue_fn=_record_and_ok,
        )
        aba_picker._handle_omnibox_result(
            OmniboxResult("queue-task", "Prompt A", None, None),
            queue_fn=_record_and_ok,
        )
        assert len(aba_picker.jobs) == 2
        assert getattr(aba_picker, "_omnibox_last_prompt", "") == "Prompt A"
        # B settles first -> A's retained draft must remain untouched
        _wb, db = aba_picker.jobs[1]
        db(b_outcome)
        assert getattr(aba_picker, "_omnibox_last_prompt", "") == "Prompt A"
        # A then succeeds -> clears retained draft cleanly
        _wa, da = aba_picker.jobs[0]
        da(({"id": "task-a-ok"}, None))
        assert getattr(aba_picker, "_omnibox_last_prompt", "") == ""


def test_omnibox_client_bypasses_configured_http_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from http.server import BaseHTTPRequestHandler, HTTPServer

    proxy_hits: list[str] = []
    direct_hits: list[tuple[str, str, dict[str, Any]]] = []

    class _ProxyHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            proxy_hits.append(self.path)
            self.send_response(403)
            self.end_headers()

        def log_message(self, *_args: Any) -> None:
            return None

    class _DirectHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            direct_hits.append((self.path, self.headers.get("Authorization") or "", body))
            if self.path == "/api/v1/decisions/route":
                resp_payload: dict[str, Any] = {
                    "action": "route-existing",
                    "ask_type": "route-verbatim",
                    "omnibox_outcome": "route-existing",
                    "target_worktree_id": "wt-direct-1",
                    "target_short_id": "1",
                    "top_candidates": [],
                    "ask_probability": 0.9,
                    "target_probability": 0.9,
                    "target_margin": 0.8,
                    "gate_reasons": [],
                    "model": "microsoft-decision-1-1",
                    "tier": "tier1-choice",
                    "waves": 1,
                    "latency_ms": 12.0,
                    "degraded": False,
                }
            else:
                resp_payload = {"id": "task-direct-1", "status": "queued"}
            encoded = json.dumps(resp_payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_args: Any) -> None:
            return None

    proxy_srv = HTTPServer(("127.0.0.1", 0), _ProxyHandler)
    direct_srv = HTTPServer(("127.0.0.1", 0), _DirectHandler)
    proxy_thread = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
    direct_thread = threading.Thread(target=direct_srv.serve_forever, daemon=True)
    proxy_thread.start()
    direct_thread.start()
    try:
        proxy_url = f"http://127.0.0.1:{proxy_srv.server_address[1]}"
        direct_url = f"http://127.0.0.1:{direct_srv.server_address[1]}"
        monkeypatch.setenv("http_proxy", proxy_url)
        monkeypatch.setenv("HTTP_PROXY", proxy_url)
        monkeypatch.setenv("no_proxy", "")
        monkeypatch.setenv("NO_PROXY", "")

        verdict = oc.route_prompt(
            "Sensitive local prompt",
            bridge_url=direct_url,
            bridge_token="bridge-secret",
        )
        assert verdict.degraded is False
        assert verdict.target_worktree_id == "wt-direct-1"

        queued = oc.queue_dispatch_task(
            "Sensitive local task",
            repo="github.com/AcmeOrg/RealRepo",
            dedup_key="dk-direct-1",
            dispatch_url=direct_url,
            dispatch_token="dispatch-secret",
        )
        assert queued["id"] == "task-direct-1"
        assert proxy_hits == []
        assert len(direct_hits) == 2
        assert direct_hits[0][0] == "/api/v1/decisions/route"
        assert direct_hits[0][1] == "Bear" + "er " + "bridge-secret"
        assert direct_hits[1][0] == "/tasks"
        assert direct_hits[1][1] == "Bear" + "er " + "dispatch-secret"
    finally:
        proxy_srv.shutdown()
        direct_srv.shutdown()
        proxy_srv.server_close()
        direct_srv.server_close()
        proxy_thread.join(timeout=2.0)
        direct_thread.join(timeout=2.0)


def test_omnibox_mock_mode_simulates_default_queue_without_live_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network_calls: list[str] = []
    monkeypatch.setattr(
        oc,
        "_open_direct",
        lambda req, **_kw: network_calls.append(str(req.full_url)),
    )
    monkeypatch.setattr(
        urllib.request.OpenerDirector,
        "open",
        lambda _self, req, *_a, **_kw: network_calls.append(str(getattr(req, "full_url", req))),
    )
    monkeypatch.setattr(
        oc,
        "queue_dispatch_task",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("live queue must not run")),
    )

    class _MockSource:
        LOCAL = ("Local", "WSL")
        LOCAL_LABEL = "Local"

        def machines(self) -> list[tuple[str, str]]:
            return [("Local", "WSL")]

        def load(self) -> list[dict[str, Any]]:
            return []

        def bucket(
            self, rows: list[dict[str, Any]]
        ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
            return (rows, [], [])

        def for_machine(
            self, rows: list[dict[str, Any]], _m: str, _e: str
        ) -> list[dict[str, Any]]:
            return rows

        def is_local(self, _m: str, _e: str) -> bool:
            return True

    async def _run() -> None:
        mock_app = PickerApp(_MockSource(), live=False, mock_mode=True)
        notices: list[str] = []
        async with mock_app.run_test() as pilot:
            await pilot.pause()
            picker = mock_app.query_one(PickerScreen)
            orig_notify = picker.notify

            def _record_notify(message: str, *args: Any, **kwargs: Any) -> None:
                notices.append(str(message))
                orig_notify(message, *args, **kwargs)

            monkeypatch.setattr(picker, "notify", _record_notify)
            await pilot.press("ctrl+p")
            await pilot.pause()
            assert isinstance(mock_app.screen, OmniboxScreen)
            mock_app.screen.query_one("#omnibox-prompt", Input).value = "Mock queued task"
            await pilot.press("enter")
            for _ in range(30):
                if isinstance(mock_app.screen, OmniboxScreen) and mock_app.screen._verdict is not None:
                    break
                await asyncio.sleep(0.02)
            await pilot.pause()
            assert isinstance(mock_app.screen, OmniboxScreen)
            assert mock_app.screen._verdict is not None
            assert "mock_mode_simulated" in mock_app.screen._verdict.gate_reasons
            await pilot.press("4")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert getattr(picker, "_omnibox_last_prompt", "") == ""
        assert network_calls == []
        assert any("mock mode" in msg.lower() for msg in notices)

    asyncio.run(_run())



