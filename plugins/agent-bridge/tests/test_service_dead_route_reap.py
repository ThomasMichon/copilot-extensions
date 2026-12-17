"""Tests for reaping advertised-but-dead active routes in _ensure_daemon / _service_start."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from agent_bridge import __main__ as m


def test_ensure_daemon_reaps_dead_active_and_promotes_live_previous(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from zdd import routing

    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    monkeypatch.setattr(m, "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(m, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: False)

    calls: list[str] = []
    running = {"live": False}

    def fake_reap(
        config_dir: object, *, service: str | None = None, **_kwargs: Any,
    ) -> dict[str, Any]:
        calls.append(f"{config_dir}:{service}")
        running["live"] = True
        return {
            "reaped": True,
            "reason": "promoted previous",
            "dead_port": 51000,
            "promoted_port": 51001,
        }

    monkeypatch.setattr(routing, "reap_stale_active", fake_reap)
    monkeypatch.setattr(m, "_service_is_running", lambda: running["live"])
    monkeypatch.setattr(
        m,
        "_spawn_detached_daemon",
        lambda: (_ for _ in ()).throw(AssertionError("must not spawn when previous promoted")),
    )

    assert m._ensure_daemon() is True
    assert calls == [f"{tmp_path}:agent-bridge"]


def test_service_start_reaps_dead_active_before_spawning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from zdd import routing

    monkeypatch.setattr(m, "_INSTALL_DIR", str(tmp_path))
    monkeypatch.setattr(m, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: False)
    monkeypatch.setattr(m, "_systemd_available", lambda: False)
    monkeypatch.setattr(sys, "platform", "linux")

    order: list[str] = []
    running = {"live": False}

    def fake_reap(
        config_dir: object, *, service: str | None = None, **_kwargs: Any,
    ) -> dict[str, Any]:
        order.append("reap")
        return {
            "reaped": True,
            "reason": "cleared dead active",
            "dead_port": 51000,
            "promoted_port": None,
        }

    def fake_spawn() -> None:
        order.append("spawn")
        running["live"] = True

    monkeypatch.setattr(routing, "reap_stale_active", fake_reap)
    monkeypatch.setattr(m, "_service_is_running", lambda: running["live"])
    monkeypatch.setattr(m, "_spawn_detached_daemon", fake_spawn)
    monkeypatch.setattr(m, "_wait_for_service_start", lambda **_k: True)
    monkeypatch.setattr(m, "_service_port", lambda: 52000)

    m._service_start()

    assert order == ["reap", "spawn"]
    assert "agent-bridge started (port 52000)" in capsys.readouterr().out
