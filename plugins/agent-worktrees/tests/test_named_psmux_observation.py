"""Regression tests for named PSMux observation and pane-create/cutover errors."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import pytest

from agent_remote_driver import mux_creation, mux_inventory, mux_observation
from agent_remote_driver.mux_observation_types import Observation, ObservationUnavailable
from agent_worktrees import output, pane_lifecycle, psmux_observation, sessions
from agent_worktrees.mux_list_result import MuxObservationUnavailable


def test_named_session_exists_surfaces_inventory_detail_and_uses_bounded_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: pytest.fail("must not spawn psmux CLI"),
    )
    detail = "A live mux server is missing its registration: pid 4242 (launched with 'server -s __warm__')"
    seen_timeouts: list[float] = []

    def fail_inventory(*, timeout: float, data_dir: Path | None = None) -> dict[str, tuple[str, int]]:
        seen_timeouts.append(timeout)
        raise ObservationUnavailable(detail)

    monkeypatch.setattr(mux_inventory, "observe_registrations", fail_inventory)
    with pytest.raises(MuxObservationUnavailable) as caught:
        sessions.has_mux_session_named("wt-diagnostic", mux="psmux", timeout=9.0)

    message = str(caught.value)
    assert message.startswith("Native mux presence observation is unavailable (")
    assert f"wt-diagnostic=native-query-unavailable: {detail}" in message
    assert seen_timeouts and 0 < seen_timeouts[0] <= 5.0


def test_named_session_exists_recovers_from_transient_inventory_churn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)
    calls = 0

    def flaky_inventory(*, timeout: float, data_dir: Path | None = None) -> dict[str, tuple[str, int]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ObservationUnavailable("Native mux identity changed during observation")
        return {}

    monkeypatch.setattr(mux_inventory, "observe_registrations", flaky_inventory)
    assert sessions.has_mux_session_named("wt-transient", mux="psmux") is False
    assert calls == 2


def test_named_session_exists_rejects_unsupported_session_name_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mux_observation,
        "observe_psmux_many",
        lambda names, *, timeout=1.0: {names[0]: Observation("unsupported", "unsupported-target")},
    )
    monkeypatch.setattr(mux_observation, "last_inventory_errors", dict)
    with pytest.raises(MuxObservationUnavailable, match="unsupported-target"):
        psmux_observation.named_session_exists("../escape")


@pytest.mark.parametrize("session_name", [None, "wt-diagnostic"])
@pytest.mark.parametrize(
    "exc",
    [
        MuxObservationUnavailable(
            "Native mux presence observation is unavailable "
            "(wt-diagnostic=native-query-unavailable: uncovered pid 99)"
        ),
        ObservationUnavailable("PSMux observation unavailable: native-query-unavailable"),
    ],
)
def test_pane_create_returns_structured_spawned_nothing_on_observation_error(
    monkeypatch: pytest.MonkeyPatch,
    session_name: str | None,
    exc: Exception,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> bool:
        raise exc

    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: "psmux")
    monkeypatch.setattr(sessions, "has_mux_session", fail)
    monkeypatch.setattr(sessions, "has_mux_session_named", fail)
    monkeypatch.setattr(
        mux_creation,
        "run",
        lambda *_a, **_k: pytest.fail("must not spawn when observation is unavailable"),
    )

    result = pane_lifecycle.pane_create(
        "diagnostic",
        "/w/diagnostic",
        ["copilot"],
        mux="psmux",
        session_name=session_name,
    )
    assert result["ok"] is False
    assert result["spawned_nothing"] is True
    assert result["new_pane"] is None
    assert result["pane_id"] is None
    assert result["mux_session"] == "wt-diagnostic"
    assert result["error"] == str(exc)

    emitted_payloads: list[dict[str, object]] = []
    monkeypatch.setattr(
        output,
        "_json_output",
        lambda payload: emitted_payloads.append(payload),
    )
    args = argparse.Namespace(
        worktree_id="diagnostic",
        work_dir="/w/diagnostic",
        mux="psmux",
        session_name=session_name,
        payload_receipt_token=None,
        initial_prompt=None,
        receipt_timeout=8.0,
        startup_grace=3.5,
        env=[],
        cmd=["--", "copilot"],
    )
    rc = pane_lifecycle.cmd_pane_create(args)
    assert rc == 1
    assert len(emitted_payloads) == 1
    emitted = emitted_payloads[0]
    assert emitted["ok"] is False
    assert emitted["spawned_nothing"] is True
    assert emitted["error"] == str(exc)
