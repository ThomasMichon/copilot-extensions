"""Tests for producer-acknowledged project-wide current-roster refresh."""

from __future__ import annotations

import argparse
import json
import threading
import time
from pathlib import Path
from typing import Any, cast

import pytest

from agent_worktrees import config as aw_cfg
from agent_worktrees import list_watchdog, tracking
from agent_worktrees import worktrees_client as client
from agent_worktrees import worktrees_producer as producer
from agent_worktrees import worktrees_projection as projection
from agent_worktrees import worktrees_refresh as refresh
from agent_worktrees.worktrees_projection_index import ProjectionError, ProjectionUnavailable
from agent_worktrees.worktrees_runtime import WorktreesRuntime
from agent_worktrees.worktrees_runtime_contract import request_selection


def _row(worktree_id: str, *, title: str = "sample") -> dict[str, Any]:
    return {
        "id": worktree_id,
        "codename": worktree_id,
        "status": "active",
        "platform": "windows",
        "path": f"/tmp/{worktree_id}",
        "branch": f"worktree/{worktree_id}",
        "checkout_present": True,
        "title": title,
    }


def _runtime(tmp_path: Path, *, clock: list[float] | None = None) -> tuple[WorktreesRuntime, threading.Event]:
    wake = threading.Event()
    now_fn = (lambda: clock[0]) if clock is not None else time.monotonic
    rt = WorktreesRuntime(tmp_path / "proj.sqlite3", wake=wake, now=now_fn)
    rt.activate()
    wake.clear()
    return rt, wake


def test_runtime_health_advertises_project_refresh_capability(tmp_path: Path) -> None:
    rt, _wake = _runtime(tmp_path)
    try:
        caps = rt.health()["capabilities"]
        assert refresh.PROJECT_REFRESH_CAPABILITY in caps
    finally:
        rt.shutdown()


@pytest.mark.parametrize(
    "overrides",
    [
        {"project_refresh_id": "not-hex"},
        {"project_refresh_id": "a" * 31},
        {"project_refresh_id": "A" * 32},
        {"project_refresh_id": "a" * 32, "worktree_id": "wt-1"},
        {"project_refresh_id": "a" * 32, "codename": "demo"},
        {"project_refresh_id": "a" * 32, "passive": True},
        {"project_refresh_id": "a" * 32, "bootstrap": True},
        {"project_refresh_id": "a" * 32, "refresh_id": "b" * 32, "worktree_id": "wt-1"},
    ],
)
def test_request_selection_rejects_invalid_project_refresh_requests(overrides: dict[str, Any]) -> None:
    payload: dict[str, Any] = {
        "contract_version": 1,
        "project": "demo",
        "include_missing": False,
        **overrides,
    }
    with pytest.raises(ProjectionError):
        request_selection(payload)


def test_feed_stream_rejects_project_refresh_id(tmp_path: Path) -> None:
    rt, _wake = _runtime(tmp_path)
    try:
        payload = {
            "contract_version": 1,
            "project": "demo",
            "include_missing": False,
            "project_refresh_id": "a" * 32,
        }
        events = list(rt.feed.stream(payload, lambda: False))
        assert len(events) == 1
        assert events[0]["type"] == "error"
        assert events[0]["error"]["code"] == "invalid-request"
    finally:
        rt.shutdown()


def test_project_refresh_barrier_rejects_prior_sweep_and_mints_receipt_on_next_full_publish(
    tmp_path: Path,
) -> None:
    clock = [100.0]
    rt, wake = _runtime(tmp_path, clock=clock)
    try:
        # Initial publication exists before the refresh request arrives.
        rt.publish("demo", [_row("wt-old")], observed_at=1000.0, collected_from=99.0)
        req_id = "1" * 32
        payload: dict[str, Any] = {
            "contract_version": 1,
            "project": "demo",
            "platform_filter": "windows",
            "include_missing": False,
            "project_refresh_id": req_id,
        }

        # First call registers request, wakes monitor once, returns unready.
        first = rt.handle(payload)
        assert first["ok"] is False
        assert first["error"]["code"] == "unready"
        assert wake.is_set() is True
        assert f"project:{req_id}" in rt.pending_refresh_ids().get("demo", set())

        # Repeated polling with same ID is wake-free.
        wake.clear()
        second = rt.handle(payload)
        assert second["ok"] is False
        assert second["error"]["code"] == "unready"
        assert wake.is_set() is False

        # Changing selection on the same ID fails closed with invalid-request.
        changed = rt.handle({**payload, "include_missing": True})
        assert changed["ok"] is False
        assert changed["error"]["code"] == "invalid-request"

        # An already-started sweep that did not capture req_id cannot satisfy it.
        rt.publish("demo", [_row("wt-old")], observed_at=1001.0, collected_from=99.5)
        still_waiting = rt.handle(payload)
        assert still_waiting["ok"] is False
        assert still_waiting["error"]["code"] == "unready"

        # An incremental publish cannot satisfy a project refresh even if IDs are passed.
        rt.publish(
            "demo", [_row("wt-inc")], observed_at=1002.0, collected_from=100.5,
            project_refresh_ids=(req_id,), incremental=(("wt-inc",), 2),
        )
        still_waiting_inc = rt.handle(payload)
        assert still_waiting_inc["ok"] is False
        assert still_waiting_inc["error"]["code"] == "unready"

        # Next eligible full sweep captures req_id and completes it with committed generation/revision.
        captured = rt.refreshes.pending_project_ids("demo", now=rt.clock())
        assert captured == (req_id,)
        rt.publish(
            "demo", [_row("wt-fresh")], observed_at=1003.0, collected_from=101.0,
            project_refresh_ids=captured,
        )
        done = rt.handle(payload)
        assert done["ok"] is True
        assert [r["id"] for r in done["worktrees"]] == ["wt-fresh"]
        receipt = done["project_refresh"]
        assert receipt == {
            "request_id": req_id,
            "generation": done["projection"]["generation"],
            "revision": done["projection"]["revision"],
        }
        assert refresh.project_refresh_receipt_matches(receipt, done)
    finally:
        rt.shutdown()


def test_project_refresh_scope_rejects_only_captured_ids_on_error_and_prunes_abandoned(
    tmp_path: Path,
) -> None:
    clock = [200.0]
    rt, _wake = _runtime(tmp_path, clock=clock)
    try:
        req1 = "2" * 32
        req2 = "3" * 32
        base = {
            "contract_version": 1,
            "project": "demo",
            "include_missing": False,
        }
        assert rt.handle({**base, "project_refresh_id": req1})["error"]["code"] == "unready"

        with pytest.raises(RuntimeError, match="boom"):
            with refresh.project_refresh_scope(rt.refreshes, "demo", now=rt.clock()) as captured:
                assert captured == [req1]
                # req2 arrives after collection started; failure must NOT reject req2.
                assert rt.handle({**base, "project_refresh_id": req2})["error"]["code"] == "unready"
                raise RuntimeError("boom")

        failed = rt.handle({**base, "project_refresh_id": req1})
        assert failed["ok"] is False
        assert failed["error"]["code"] == "refresh-unavailable"

        # req2 remains pending until completed or expired.
        still_pending = rt.handle({**base, "project_refresh_id": req2})
        assert still_pending["ok"] is False
        assert still_pending["error"]["code"] == "unready"

        # Advancing past TTL without polling prunes abandoned req2.
        clock[0] += refresh.PROJECT_REFRESH_TTL_SECONDS + 1.0
        assert rt.refreshes.pending_project_ids("demo", now=rt.clock()) == ()
    finally:
        rt.shutdown()


def test_emit_current_project_refresh_recovers_cold_resident_and_preserves_refresh_intent(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import config as cfg
    from agent_worktrees import list_cache, status_monitor_runtime

    monkeypatch.setattr(cfg, "project_name", lambda: "demo")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "windows")
    monkeypatch.setattr(list_cache, "cache_key", lambda *a, **kw: "k")
    monkeypatch.setattr(list_cache, "note_demand", lambda *a, **kw: None)
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)

    started = 0

    def ensure_monitor() -> bool:
        nonlocal started
        started += 1
        return True

    monkeypatch.setattr(status_monitor_runtime, "_ensure_status_monitor", ensure_monitor)
    monkeypatch.setattr(list_watchdog, "pipe_closed", lambda _stream: False)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    health_calls = 0

    def fake_health() -> dict[str, Any]:
        nonlocal health_calls
        health_calls += 1
        if health_calls == 1:
            raise ConnectionError("resident current-roster endpoint is unavailable")
        return {"capabilities": [refresh.PROJECT_REFRESH_CAPABILITY]}

    monkeypatch.setattr(client, "read_health", fake_health)

    seen_requests: list[dict[str, Any]] = []
    gen = "f" * 32

    def fake_resident(req: dict[str, Any]) -> dict[str, Any]:
        seen_requests.append(dict(req))
        req_id = req["project_refresh_id"]
        if len(seen_requests) == 1:
            raise client._ResidentUnready("unready: requested project refresh is awaiting publication")
        return {
            "ok": True,
            "contract_version": 1,
            "worktrees": [_row("wt-1")],
            "projection": {
                "quality": "current",
                "schema_version": projection.SCHEMA_VERSION,
                "generation": gen,
                "revision": 4,
                "observed_at": time.time(),
                "roster_count": 1,
                "selected_count": 1,
            },
            "project_refresh": {
                "request_id": req_id,
                "generation": gen,
                "revision": 4,
            },
        }

    monkeypatch.setattr(client, "_resident", fake_resident)

    from agent_worktrees.list_arguments import add_parsers

    parser = argparse.ArgumentParser(prog="agent-worktrees")
    add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["list", "--json", "--current", "--refresh"])

    rc = client.emit_current(args)
    assert rc == 0
    assert started == 1
    assert len(seen_requests) == 2
    assert seen_requests[0]["project_refresh_id"] == seen_requests[1]["project_refresh_id"]
    emitted = json.loads(capfd.readouterr().out)
    assert emitted["project_refresh"]["request_id"] == seen_requests[0]["project_refresh_id"]
    assert emitted["project_refresh"]["revision"] == 4
    assert isinstance(emitted["project_refresh"]["wait_s"], float)
    assert emitted["project_refresh"]["wait_s"] >= 0.0


def test_emit_current_project_refresh_refuses_older_resident_lacking_capability(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import config as cfg
    from agent_worktrees import list_cache

    monkeypatch.setattr(cfg, "project_name", lambda: "demo")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "windows")
    monkeypatch.setattr(list_cache, "cache_key", lambda *a, **kw: "k")
    monkeypatch.setattr(list_cache, "note_demand", lambda *a, **kw: None)
    monkeypatch.setattr(list_watchdog, "pipe_closed", lambda _stream: False)
    monkeypatch.setattr(client, "read_health", lambda: {"capabilities": ["worktrees-current-v1"]})

    from agent_worktrees.list_arguments import add_parsers

    parser = argparse.ArgumentParser(prog="agent-worktrees")
    add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["list", "--json", "--current", "--refresh"])

    rc = client.emit_current(args)
    assert rc != 0
    captured = capfd.readouterr()
    assert refresh.PROJECT_REFRESH_CAPABILITY in (captured.out + captured.err)


def test_validate_result_rejects_mismatched_project_refresh_receipt() -> None:
    gen = "d" * 32
    req_id = "c" * 32
    request: dict[str, Any] = {
        "contract_version": 1,
        "project": "demo",
        "worktree_id": None,
        "codename": None,
        "status_filter": None,
        "platform_filter": "windows",
        "include_missing": False,
        "project_refresh_id": req_id,
    }
    base_result: dict[str, Any] = {
        "ok": True,
        "contract_version": 1,
        "worktrees": [_row("wt-1")],
        "projection": {
            "quality": "current",
            "schema_version": projection.SCHEMA_VERSION,
            "generation": gen,
            "revision": 3,
            "observed_at": time.time(),
            "roster_count": 1,
            "selected_count": 1,
        },
    }
    with pytest.raises(ProjectionUnavailable, match="project refresh"):
        client.validate_result(base_result, request)
    wrong_id = {
        **base_result,
        "project_refresh": {"request_id": "b" * 32, "generation": gen, "revision": 3},
    }
    with pytest.raises(ProjectionUnavailable, match="project refresh"):
        client.validate_result(wrong_id, request)


def test_publish_active_project_forces_full_sweep_and_excludes_mid_read_arrivals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, _wake = _runtime(tmp_path)
    try:
        req_before = "9" * 32
        req_during = "8" * 32
        rt.handle({
            "contract_version": 1,
            "project": "demo",
            "include_missing": False,
            "project_refresh_id": req_before,
        })
        monkeypatch.setattr(aw_cfg, "tracking_dir", lambda _p: tmp_path)

        def fake_list_records(_d: Path, **_kw: Any) -> list[Any]:
            # Admitted AFTER collection started: must NOT be captured by this sweep.
            rt.handle({
                "contract_version": 1,
                "project": "demo",
                "include_missing": False,
                "project_refresh_id": req_during,
            })
            return []

        monkeypatch.setattr(tracking, "list_records", fake_list_records)
        monkeypatch.setattr(rt.incremental, "get", lambda _p: object())

        inc_called = False
        captured_by_full: list[str] = []

        def fake_inc(*_a: Any, **_kw: Any) -> int:
            nonlocal inc_called
            inc_called = True
            return 0

        def fake_full(*_a: Any, **kw: Any) -> int:
            captured_by_full.extend(kw.get("project_refresh_ids") or ())
            return 0

        monkeypatch.setattr(producer, "_publish_active_project_incremental", fake_inc)
        monkeypatch.setattr(producer, "_publish_active_project_records", fake_full)

        producer._publish_active_project(rt, "demo", allow_incremental=True, sweep_mode="active")
        assert inc_called is False
        assert captured_by_full == [req_before]
        # req_during remains pending for the next sweep.
        assert rt.refreshes.pending_project_ids("demo", now=rt.clock()) == (req_before, req_during)
    finally:
        rt.shutdown()


def test_publish_records_rejects_project_refresh_on_partial_unobserved_mux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from agent_worktrees import sessions

    rt, _wake = _runtime(tmp_path)
    try:
        req_id = "7" * 32
        payload: dict[str, Any] = {
            "contract_version": 1,
            "project": "demo",
            "include_missing": False,
            "project_refresh_id": req_id,
        }
        assert rt.handle(payload)["error"]["code"] == "unready"
        monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _r: sessions.SessionContext())
        monkeypatch.setattr(aw_cfg, "project_dir", lambda _p: tmp_path)
        monkeypatch.setattr(aw_cfg, "load_config", lambda *_a, **_kw: SimpleNamespace(default_repo=SimpleNamespace(anchor=tmp_path)))

        producer._publish_active_project_records(
            rt,
            "demo",
            [],
            collected_from=rt.clock(),
            pre_refreshed=((), set()),
            pre_mux=({"wt-ok": sessions.MuxInfo(exists=True, clients=1)}, True, {"wt-unobserved"}),
            project_refresh_ids=[req_id],
        )
        res = rt.handle(payload)
        assert res["ok"] is False
        assert res["error"]["code"] == "refresh-unavailable"
        assert "complete mux observations" in res["error"]["message"]
    finally:
        rt.shutdown()


def test_emit_current_project_refresh_excludes_final_read_and_enrichment_from_wait_s(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import bridge_turn_evidence, list_cache
    from agent_worktrees.list_arguments import add_parsers

    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(aw_cfg, "project_name", lambda: "demo")
    monkeypatch.setattr(aw_cfg, "detect_platform", lambda: "windows")
    monkeypatch.setattr(list_cache, "cache_key", lambda *a, **kw: "k")
    monkeypatch.setattr(list_cache, "note_demand", lambda *a, **kw: None)
    monkeypatch.setattr(list_watchdog, "pipe_closed", lambda _stream: False)
    monkeypatch.setattr(client, "read_health", lambda: {"capabilities": [refresh.PROJECT_REFRESH_CAPABILITY]})

    gen = "a" * 32
    calls = 0

    def fake_resident(req: dict[str, Any]) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            clock[0] += 1.95  # waiting while producer sweep runs
            raise client._ResidentUnready("unready: requested project refresh is awaiting publication")
        clock[0] += 0.6  # final socket read/validation latency must NOT enter wait_s
        return {
            "ok": True,
            "contract_version": 1,
            "worktrees": [{**_row("wt-1"), "last_session_id": "11111111-1111-4111-8111-111111111111"}],
            "projection": {
                "quality": "current",
                "schema_version": projection.SCHEMA_VERSION,
                "generation": gen,
                "revision": 7,
                "observed_at": time.time(),
                "roster_count": 1,
                "selected_count": 1,
            },
            "project_refresh": {"request_id": req["project_refresh_id"], "generation": gen, "revision": 7},
        }

    def slow_annotate(*_a: Any, **_kw: Any) -> None:
        clock[0] += 3.0  # post-read enrichment delay must NOT enter wait_s

    monkeypatch.setattr(client, "_resident", fake_resident)
    monkeypatch.setattr(bridge_turn_evidence, "annotate_list", slow_annotate)

    parser = argparse.ArgumentParser(prog="agent-worktrees")
    add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["list", "--json", "--current", "--refresh"])
    assert client.emit_current(args) == 0
    emitted = json.loads(capfd.readouterr().out)
    # 1.95s unready call + 0.05s backoff sleep = 2.0s; excludes both 0.6s final read & 3.0s annotate.
    assert emitted["project_refresh"]["wait_s"] == pytest.approx(2.0)


def test_emit_current_mux_details_project_refresh_skips_bridge_subprocess_on_head_session_rows(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import bridge_turn_evidence, list_cache
    from agent_worktrees.list_arguments import add_parsers

    monkeypatch.setattr(aw_cfg, "project_name", lambda: "demo")
    monkeypatch.setattr(aw_cfg, "detect_platform", lambda: "windows")
    monkeypatch.setattr(list_cache, "cache_key", lambda *a, **kw: "k")
    monkeypatch.setattr(list_cache, "note_demand", lambda *a, **kw: None)
    monkeypatch.setattr(list_watchdog, "pipe_closed", lambda _stream: False)
    monkeypatch.setattr(client, "read_health", lambda: {"capabilities": [refresh.PROJECT_REFRESH_CAPABILITY]})

    observe_calls = 0

    def record_bridge_probe(*_a: Any, **_kw: Any) -> Any:
        nonlocal observe_calls
        observe_calls += 1
        return None

    monkeypatch.setattr(bridge_turn_evidence, "_observe", record_bridge_probe)

    gen = "b" * 32

    def fake_read(req: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "contract_version": 1,
            "worktrees": [
                {
                    **_row("wt-1"),
                    "machine": "host-a",
                    "head_session_id": "22222222-2222-4222-8222-222222222222",
                }
            ],
            "projection": {
                "quality": "current",
                "schema_version": projection.SCHEMA_VERSION,
                "generation": gen,
                "revision": 8,
                "observed_at": time.time(),
                "roster_count": 1,
                "selected_count": 1,
            },
            "project_refresh": {"request_id": req["project_refresh_id"], "generation": gen, "revision": 8},
        }

    monkeypatch.setattr(client, "read_current", fake_read)

    parser = argparse.ArgumentParser(prog="agent-worktrees")
    add_parsers(parser.add_subparsers(dest="command"))
    # Control: without --mux-details, head-session rows trigger _observe.
    assert client.emit_current(parser.parse_args(["list", "--json", "--current", "--refresh"])) == 0
    capfd.readouterr()
    assert observe_calls == 1
    # With --mux-details (Bridge's exact argv), _observe is suppressed.
    assert client.emit_current(parser.parse_args(["list", "--json", "--mux-details", "--current", "--refresh"])) == 0
    emitted = json.loads(capfd.readouterr().out)
    assert emitted["project_refresh"]["revision"] == 8
    assert observe_calls == 1


def test_project_refresh_observes_custom_managed_mux_sessions_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from agent_worktrees import sessions

    rt, _wake = _runtime(tmp_path)
    try:
        record = SimpleNamespace(worktree_id="wt-custom")
        monkeypatch.setattr(
            sessions, "mux_status_for_display",
            lambda _ids: {"wt-custom": sessions.MuxInfo(exists=False, clients=0)},
        )

        class _FakeManagedMuxCache:
            def get(self, _proj: str, _wid: str) -> dict[str, Any]:
                return {
                    "live": True,
                    "mux_session": "manager-custom-name",
                    "attached_clients": 2,
                    "received_at": time.time(),
                    "mapping_revision": 1,
                }

        # Ordinary read (bypass_display_scope=False) retains cached custom-named overlay.
        mux_map_ord, ok_ord, unobs_ord = producer._observe_mux_state(
            cast(Any, [record]), "demo", rt, _FakeManagedMuxCache(), set(), bypass_display_scope=False,
        )
        assert ok_ord is True
        assert unobs_ord == set()
        assert mux_map_ord["wt-custom"].exists is True
        assert mux_map_ord["wt-custom"].clients == 2

        # Project refresh with live custom-named session uses fresh client count and stays observed.
        monkeypatch.setattr(sessions, "_list_mux_sessions", lambda **_kw: {"manager-custom-name": 1})
        mux_live, ok_live, unobs_live = producer._observe_mux_state(
            cast(Any, [record]), "demo", rt, _FakeManagedMuxCache(), set(), bypass_display_scope=True,
        )
        assert ok_live is True
        assert unobs_live == set()
        assert mux_live["wt-custom"].exists is True
        assert mux_live["wt-custom"].clients == 1

        # Project refresh when custom-named session exited does not overlay stale cached live state.
        monkeypatch.setattr(sessions, "_list_mux_sessions", lambda **_kw: {})
        mux_gone, ok_gone, unobs_gone = producer._observe_mux_state(
            cast(Any, [record]), "demo", rt, _FakeManagedMuxCache(), set(), bypass_display_scope=True,
        )
        assert ok_gone is True
        assert unobs_gone == set()
        assert mux_gone["wt-custom"].exists is False
        assert mux_gone["wt-custom"].clients == 0

        # Project refresh when native mux probe fails marks wt-custom unobserved (refuses receipt).
        monkeypatch.setattr(sessions, "_list_mux_sessions", lambda **_kw: None)
        _mux_fail, _ok_fail, unobs_fail = producer._observe_mux_state(
            cast(Any, [record]), "demo", rt, _FakeManagedMuxCache(), set(), bypass_display_scope=True,
        )
        assert unobs_fail == {"wt-custom"}
    finally:
        rt.shutdown()


def test_project_refresh_rejects_on_corrupt_tracking_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from agent_worktrees import sessions

    rt, _wake = _runtime(tmp_path)
    try:
        tracking_dir = tmp_path / "tracking"
        tracking_dir.mkdir()
        # Corrupt YAML tracking record (uppercase .YAML on Windows) that list_records() silently skips.
        (tracking_dir / ("broken-0001.YAML" if __import__("os").name == "nt" else "broken-0001.yaml")).write_text(
            "::: [unclosed yaml\n", encoding="utf-8",
        )

        req_id = "5" * 32
        payload: dict[str, Any] = {
            "contract_version": 1,
            "project": "demo",
            "include_missing": False,
            "project_refresh_id": req_id,
        }
        assert rt.handle(payload)["error"]["code"] == "unready"

        monkeypatch.setattr(aw_cfg, "tracking_dir", lambda _p: tracking_dir)
        monkeypatch.setattr(aw_cfg, "project_dir", lambda _p: tmp_path)
        monkeypatch.setattr(aw_cfg, "load_config", lambda *_a, **_kw: SimpleNamespace(default_repo=SimpleNamespace(anchor=tmp_path)))
        monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _r: sessions.SessionContext())
        monkeypatch.setattr(sessions, "mux_status_for_display", lambda _ids: {})

        producer._publish_active_project(rt, "demo", allow_incremental=False, sweep_mode="full")
        res = rt.handle(payload)
        assert res["ok"] is False
        assert res["error"]["code"] == "refresh-unavailable"
        assert "tracking read failed" in res["error"]["message"]
    finally:
        rt.shutdown()


def test_two_project_sweep_isolates_liveness_cache_for_project_b_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from agent_worktrees import sessions, worktrees_incremental_liveness as liveness

    state_dir = tmp_path / "session-state"
    state_dir.mkdir()
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)

    rt, _wake = _runtime(tmp_path)
    try:
        # Project A populates the outer shared sweep liveness cache when state_dir is empty.
        with liveness.sweep_liveness_scope():
            wts_a, _, _, _ = liveness.collect_bridge_live_observations()
            assert wts_a == set()

            # A live bridge session starts BEFORE Project B's project refresh is admitted.
            sess_dir = state_dir / "sess-b"
            sess_dir.mkdir()
            (sess_dir / "bridge.lock").write_text(
                json.dumps({"pid": 12345, "worktree_id": "wt-b"}), encoding="utf-8",
            )
            from agent_worktrees import locks

            monkeypatch.setattr(locks, "read_lock", lambda p: json.loads(Path(p).read_text(encoding="utf-8")))
            monkeypatch.setattr(locks, "lock_is_live", lambda _d: True)

            # Without fresh_liveness_scope, the outer sweep cache still holds A's empty scan.
            cached_wts, _, _, _ = liveness.collect_bridge_live_observations()
            assert cached_wts == set()

            # Project B's project-refresh batch runs inside fresh_liveness_scope() via producer.
            req_b = "4" * 32
            assert rt.handle({
                "contract_version": 1,
                "project": "proj-b",
                "include_missing": False,
                "project_refresh_id": req_b,
            })["error"]["code"] == "unready"

            observed_bridge_wts: set[str] = set()
            orig_collect = liveness.collect_bridge_live_observations

            def spy_collect() -> Any:
                res = orig_collect()
                observed_bridge_wts.update(res[0])
                return res

            monkeypatch.setattr(liveness, "collect_bridge_live_observations", spy_collect)
            monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _r: sessions.SessionContext())
            monkeypatch.setattr(aw_cfg, "project_dir", lambda _p: tmp_path)
            monkeypatch.setattr(aw_cfg, "load_config", lambda *_a, **_kw: SimpleNamespace(default_repo=SimpleNamespace(anchor=tmp_path)))

            producer._publish_active_project_records(
                rt,
                "proj-b",
                [],
                collected_from=rt.clock(),
                pre_refreshed=((), set()),
                pre_mux=({}, True, set()),
                project_refresh_ids=[req_b],
            )
            assert observed_bridge_wts == {"wt-b"}
    finally:
        rt.shutdown()
