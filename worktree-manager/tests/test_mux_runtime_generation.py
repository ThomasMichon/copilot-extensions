"""The package version is not a constructed runtime's immutable identity."""

from __future__ import annotations

from pathlib import Path
import sys
import time
from typing import Any

import pytest
from worktree_manager import __version__, mux_daemon
from worktree_manager import mux_daemon_cutover as cutover
from worktree_manager.runtime_identity import route_version, running_generation
from zdd import routing


def test_health_reports_own_prefix_generation_not_new_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = tmp_path / "versions" / "1.2.3+repair.old"
    old.mkdir(parents=True)
    (tmp_path / "current-version").write_text("1.2.3+repair.new\n")
    monkeypatch.setattr(sys, "prefix", str(old))
    runtime = mux_daemon.MuxDaemonRuntime(tmp_path / "registry.json", root=tmp_path)
    health = runtime.health()
    assert health["version"] == __version__
    assert health.get("runtime_generation") == old.name


def test_route_label_alone_cannot_attest_target_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = "1.2.3+repair.new"
    route = routing.Endpoint(bind="127.0.0.1", port=1234, version=target)
    monkeypatch.setattr(cutover.ControlClient, "health", lambda _: {
        "status": "ready", "version": "1.2.3", "runtime_generation": "1.2.3+repair.old",
    })
    assert not cutover._already_at_version(route, target, root=tmp_path)


def test_passive_promotion_cannot_open_work_before_resident_lease(tmp_path: Path) -> None:
    runtime = mux_daemon.MuxDaemonRuntime(tmp_path / "registry.json", root=tmp_path, passive=True)
    assert runtime.promote() == {"adopted": False, "reason": "resident-lease-pending"}
    assert not runtime.accepting_requests()
    runtime.passive = False
    assert runtime.promote() == {"adopted": True}
    assert runtime.accepting_requests()


@pytest.mark.parametrize("generation,expected", [
    ("1.2.3+repair.new", True), ("1.2.3+repair.wrong", False),
])
def test_self_retirement_requires_successors_actual_generation(
    tmp_path: Path, generation: str, expected: bool,
) -> None:
    from test_mux_daemon_cutover_helper import _FakeMuxDaemon

    token = cutover.load_or_create_control_token(tmp_path)
    old = cutover.publish_route(cutover.pick_free_port(), root=tmp_path, pid=101, version="old")
    incoming = _FakeMuxDaemon(202, token=token, generation=generation)
    try:
        incoming.start(cutover.pick_free_port())
        assert incoming.port is not None
        cutover.publish_route(
            incoming.port, root=tmp_path, pid=incoming.pid, version="1.2.3+repair.new",
        )
        assert cutover.is_superseded(tmp_path, 101, old.generation) is expected
    finally:
        incoming.force_terminate()


def test_self_retirement_detects_supersession_after_generation_reset_or_unobserved_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A displaced daemon retires even if its generation was never captured or active.json reset."""
    from test_mux_daemon_cutover_helper import _FakeMuxDaemon

    token = cutover.load_or_create_control_token(tmp_path)
    incoming = _FakeMuxDaemon(202, token=token, generation="0.20.1-dev1")
    try:
        incoming.start(cutover.pick_free_port())
        assert incoming.port is not None
        # Runtime selection moved to 0.20.1-dev1 and active.json was recreated at generation=1.
        (tmp_path / "current-version").write_text("0.20.1-dev1\n", encoding="utf-8")
        cutover.publish_route(
            incoming.port, root=tmp_path, pid=incoming.pid, version="0.20.1-dev1",
        )
        # 1. Incumbent with generation=5 (reset counter) detects displaced newer version.
        assert cutover.is_superseded(tmp_path, 101, 5, my_version="0.17.10-dev1") is True
        # 2. Unpromoted passive with generation=None detects displaced newer version.
        assert cutover.is_superseded(tmp_path, 101, None, my_version="0.17.10-dev1") is True
        # 3. Same-version peer with reset generation does NOT falsely retire without higher generation.
        assert cutover.is_superseded(tmp_path, 101, 5, my_version="0.20.1-dev1") is False

        # End-to-end MuxDaemonRuntime.sync_self_retire() when route was published AFTER
        # process launch but BEFORE MuxDaemonRuntime construction (startup delay case).
        old_slot = tmp_path / "versions" / "0.17.10-dev1"
        old_slot.mkdir(parents=True)
        monkeypatch.setattr(sys, "prefix", str(old_slot))
        monkeypatch.setattr(cutover, "current_process_start_wall", lambda: time.time() - 10.0)
        runtime = mux_daemon.MuxDaemonRuntime(tmp_path / "registry.json", root=tmp_path, passive=True)
        assert runtime._self_retire_generation is None
        runtime.sync_self_retire(resident=False)
        assert not runtime.retire_requested
        runtime.sync_self_retire(resident=False)
        assert runtime.retire_requested is True
    finally:
        incoming.force_terminate()


def test_incoming_passive_candidate_does_not_retire_while_publication_is_delayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An incoming passive candidate must survive delayed publication even while incumbent marker is still selected."""
    import os
    from test_mux_daemon_cutover_helper import _FakeMuxDaemon

    token = cutover.load_or_create_control_token(tmp_path)
    incumbent = _FakeMuxDaemon(101, token=token, generation="0.19.0-dev1")
    try:
        incumbent.start(cutover.pick_free_port())
        assert incumbent.port is not None
        # Healthy incumbent owns active.json AND current-version still names incumbent (bootstrap activation order).
        cutover.publish_route(
            incumbent.port, root=tmp_path, pid=incumbent.pid, version="0.19.0-dev1",
        )
        active_file = cutover.routing_dir(tmp_path) / "active.json"
        earlier = time.time() - 10.0
        os.utime(active_file, (earlier, earlier))
        (tmp_path / "current-version").write_text("0.19.0-dev1\n", encoding="utf-8")

        new_slot = tmp_path / "versions" / "0.20.1-dev1"
        new_slot.mkdir(parents=True)
        monkeypatch.setattr(sys, "prefix", str(new_slot))
        monkeypatch.setattr(cutover, "current_process_start_wall", lambda: earlier + 5.0)
        candidate = mux_daemon.MuxDaemonRuntime(tmp_path / "registry.json", root=tmp_path, passive=True)
        assert candidate._self_retire_generation is None

        # Even if publication is delayed beyond two checks while incumbent is still selected, candidate survives.
        for _ in range(5):
            assert cutover.is_superseded(
                tmp_path, 202, None, my_version="0.20.1-dev1", started_at=candidate._started_at_wall,
            ) is False
            candidate.sync_self_retire(resident=False)
            assert not candidate.retire_requested
    finally:
        incumbent.force_terminate()


@pytest.mark.parametrize("relative,expected", [
    ("versions/1.2.3+repair.old", "1.2.3+repair.old"),
    ("versions/1.2.3/.venv", "1.2.3"),
    ("source/.venv", None),
])
def test_identity_uses_interpreter_layout_and_preserves_source_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str, expected: str | None,
) -> None:
    prefix = tmp_path.joinpath(*relative.split("/"))
    prefix.mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    assert running_generation() == expected
    assert route_version() == (expected or __version__)


def test_wrong_target_generation_rolls_back_without_misclassifying_old_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mux_daemon_cutover_helper import _FakeMuxDaemon, _Handle

    token = cutover.load_or_create_control_token(tmp_path)
    old = _FakeMuxDaemon(101, token=token, generation="1.2.3+repair.old")
    wrong = _FakeMuxDaemon(202, token=token, generation="1.2.3+repair.wrong")
    try:
        old.start(cutover.pick_free_port())
        assert old.port is not None
        cutover.publish_route(old.port, root=tmp_path, pid=old.pid, version=old.generation)

        def spawn(slot: Path, *, root: Path, port: int) -> Any:
            wrong.start(port)
            return _Handle(wrong)

        monkeypatch.setattr(cutover, "spawn_passive", spawn)
        result = cutover.activate_after_update(
            root=tmp_path, slot=tmp_path / "versions" / "1.2.3+repair.new",
            version="1.2.3+repair.new", health_timeout=0.2, drain_timeout=0.2,
        )
        outcome = result["result"]
        assert isinstance(outcome, dict) and not outcome["ok"], result
        assert old.alive and not wrong.alive
        routed = cutover.routed_endpoint(tmp_path)
        assert routed is not None and routed.version == old.generation
        assert cutover._health_check("127.0.0.1", old.port, root=tmp_path)
    finally:
        wrong.force_terminate()
        old.force_terminate()
