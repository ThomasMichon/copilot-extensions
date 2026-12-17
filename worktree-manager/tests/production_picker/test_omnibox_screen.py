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

from textual.app import App  # noqa: E402
from textual.widgets import Button, Input, Static  # noqa: E402

from worktree_manager.production_picker.picker_tui import omnibox_client as oc  # noqa: E402
from worktree_manager.production_picker.picker_tui.engine import (  # noqa: E402
    OmniboxResult,
    OmniboxScreen,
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

    bridge_dir = tmp_path / ".agent-bridge"
    bridge_dir.mkdir()
    (bridge_dir / "routing.json").write_text(
        json.dumps({"host": "127.0.0.1", "port": 9912}), encoding="utf-8"
    )
    (bridge_dir / "auth.yaml").write_text("token: 'secret-tok'\n", encoding="utf-8")

    url, tok = oc.resolve_bridge_endpoint(home=tmp_path)
    assert url == "http://127.0.0.1:9912"
    assert tok == "secret-tok"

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

    monkeypatch.setattr(urllib.request, "urlopen", _fail_503)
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

    monkeypatch.setattr(urllib.request, "urlopen", _ok)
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
