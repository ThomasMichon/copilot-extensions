"""Tests for owner-led writer reconciliation (`agent-bridge deploy --reconcile-writer`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from zdd import breadcrumb, diagnostics, process_exit, publication_history
from zdd.cutover_lock import CutoverLock

from agent_bridge import serving_reconcile, venue_cli, writer_reconcile
from agent_bridge.protocol import HTTP_PROTOCOL_VERSION

_REAL_PENDING_PASSIVE_SCANNER = writer_reconcile._pending_passive_process_exists
_REAL_PORT_IS_LISTENING = writer_reconcile._port_is_listening


@pytest.fixture(autouse=True)
def _isolate_host_pending_passive_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests independent of any real host agent-bridge passive daemons or ports."""
    monkeypatch.setattr(writer_reconcile, "_pending_passive_process_exists", lambda *_a, **_k: False)
    monkeypatch.setattr(writer_reconcile, "_port_is_listening", lambda *_a, **_k: False)


def _active_row(
    *, pid: int = 1001, port: int = 53971, generation: int = 34, start: str = "134431568397396069",
) -> dict[str, Any]:
    return {
        "bind": "127.0.0.1",
        "port": port,
        "pid": pid,
        "version": "0.25.19-dev1",
        "generation": generation,
        "process_start_time": start,
    }


def _active_health(
    row: dict[str, Any], *, draining: bool = False, ready: bool = True,
) -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "agent-bridge",
        "version": row["version"],
        "ready": ready,
        "draining": draining,
        "protocol_version": HTTP_PROTOCOL_VERSION,
        "slot": {"pid": row["pid"], "role": "active", "active": row.copy()},
    }


def _passive_health(
    active_row: dict[str, Any],
    *,
    pid: int = 2002,
    role: str = "passive",
    sessions_loaded: bool = False,
) -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "agent-bridge",
        "version": active_row["version"],
        "ready": True,
        "draining": False,
        "sessions_loaded": sessions_loaded,
        "protocol_version": HTTP_PROTOCOL_VERSION,
        "slot": {"pid": pid, "role": role, "active": active_row.copy()},
    }


def _write_cutover(
    root: Path,
    *,
    old: dict[str, Any] | None = None,
    new_port: int = 63248,
    new_pid: int | None = None,
    new_start: str | None = None,
    state: str = "started",
    witness: str = "cea55dc5323d4a639f47fdbc29b312d1",
    self_retirement: bool = False,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "state": state,
        "started_at": "2026-12-30T08:51:19+00:00",
        "updated_at": "2026-12-30T08:52:27+00:00",
        "pid": 99999,
        "owner_process_start_time": "134430942714314813",
        "old": old,
        "new_port": new_port,
        "new_pid": new_pid,
        "new_process_start_time": new_start,
        "error": "new daemon did not become healthy within 60s",
        "publication_witness": witness,
        "requires_writer_reconciliation": True,
    }
    if self_retirement:
        rec["self_retirement"] = True
    (root / "cutover.json").write_text(json.dumps(rec), encoding="utf-8")
    return rec


def _write_table(
    root: Path,
    active: dict[str, Any],
    *,
    previous: dict[str, Any] | None = None,
    witness: str = "cea55dc5323d4a639f47fdbc29b312d1",
) -> dict[str, Any]:
    history_entry = {
        k: active[k]
        for k in ("bind", "port", "pid", "process_start_time", "generation")
    }
    table: dict[str, Any] = {
        "active": active,
        "previous": previous,
        "publication_history": {
            "version": 1,
            "epoch": witness,
            "saturated": False,
            "entries": [history_entry],
        },
    }
    (root / "active.json").write_text(json.dumps(table), encoding="utf-8")
    return table


def _make_ref(pid: int, start: str, *, exited_ref: list[bool]) -> MagicMock:
    ref = MagicMock(pid=pid, start_time=start)
    ref.__enter__.return_value = ref
    ref.close.return_value = None
    ref.__exit__.side_effect = lambda *_a: (ref.close(), False)[1]
    ref.wait.side_effect = lambda _timeout=0: exited_ref[0]
    return ref


def test_reconcile_writer_noop_when_no_breadcrumb(tmp_path: Path) -> None:
    res = writer_reconcile.reconcile_writer(tmp_path)
    assert res["ok"] is True
    assert res["reconciled"] is False
    assert res["breadcrumb_cleared"] is False


def test_reconcile_writer_retires_unpromoted_passive_and_unblocks_observe_serving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Matches the stranded-passive cutover shape: new_pid=None in cutover.json,
    matching serving-launch receipt, verified unpromoted passive on new_port."""
    active = _active_row()
    _write_table(tmp_path, active)
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")
    _write_cutover(tmp_path, old=_active_row(pid=777, generation=29, start="134430818271121627"))
    receipt = tmp_path / "serving-launch-6167ebd4f661413993094b933bd983d5.json"
    receipt.write_text(
        json.dumps({"launch_id": "6167ebd4f661413993094b933bd983d5", "pid": 2002, "process_start_time": "134430942830221941"}),
        encoding="utf-8",
    )

    active_exited = [False]
    passive_exited = [False]
    starts = {1001: "134431568397396069", 2002: "134430942830221941"}

    core = Mock()
    core._pid_is_agent_bridge.side_effect = lambda pid: pid in (1001, 2002)

    def _health(port: int, *, host: str = "127.0.0.1", require_ready: bool = True) -> dict[str, Any] | None:
        _ = (host, require_ready)
        if port == 53971:
            return _active_health(active)
        if port == 63248 and not passive_exited[0]:
            return _passive_health(active, pid=2002)
        return None

    core._service_health_on_port.side_effect = _health
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(serving_reconcile, "_core", lambda: core)
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: starts.get(pid))
    monkeypatch.setattr(
        process_exit,
        "observe_original_exit",
        lambda pid, _start: True if pid == 777 else (passive_exited[0] if pid == 2002 else active_exited[0]),
    )

    def _open_proc(pid: int, start: str, *, allow_exited: bool = False) -> MagicMock:
        _ = allow_exited
        if pid == 1001:
            return _make_ref(pid, start, exited_ref=active_exited)
        if pid == 2002:
            return _make_ref(pid, start, exited_ref=passive_exited)
        raise AssertionError(f"unexpected pid {pid}")

    monkeypatch.setattr(process_exit, "open_process", _open_proc)

    shutdown_urls: list[str] = []

    class _FakeClient:
        def __init__(self, base_url: str, token: str, **_kw: Any) -> None:
            self.base_url = base_url
            self.token = token

        def shutdown(self) -> dict[str, Any]:
            shutdown_urls.append(self.base_url)
            passive_exited[0] = True
            return {"ok": True}

    monkeypatch.setattr(writer_reconcile, "BridgeClient", _FakeClient)

    # Before reconciliation, observe_serving refuses because cutover.json exists.
    with pytest.raises(serving_reconcile.ServingReconcileError, match="retained cutover evidence"):
        with serving_reconcile.observe_serving(tmp_path):
            pass

    res = writer_reconcile.reconcile_writer(tmp_path)
    assert res["ok"] is True
    assert res["reconciled"] is True
    assert res["breadcrumb_cleared"] is True
    assert res["retired_passive"] == {
        "pid": 2002,
        "port": 63248,
        "method": "shutdown",
        "exit_confirmed": True,
    }
    assert res["cleaned_receipts"] == [receipt.name]
    assert shutdown_urls == ["http://127.0.0.1:63248"]
    assert not (tmp_path / "cutover.json").exists()
    assert not receipt.exists()

    # After reconciliation, observe_serving succeeds cleanly!
    with serving_reconcile.observe_serving(tmp_path) as observed:
        assert observed is not None
        assert observed.route == active


def test_reconcile_writer_falls_back_to_identity_bound_terminate_and_undrains_old_survivor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = _active_row()
    _write_table(tmp_path, active)
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, state="draining")

    active_exited = [False]
    passive_exited = [False]
    draining = [True]

    core = Mock()
    core._pid_is_agent_bridge.return_value = True

    def _health(port: int, *, host: str = "127.0.0.1", require_ready: bool = True) -> dict[str, Any] | None:
        _ = (host, require_ready)
        if port == 53971:
            return _active_health(active, draining=draining[0])
        if port == 63248 and not passive_exited[0]:
            return _passive_health(active, pid=2002)
        return None

    core._service_health_on_port.side_effect = _health
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(
        diagnostics, "process_start_time", lambda pid: "134431568397396069" if pid == 1001 else "134430942830221941",
    )
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(
            pid, start, exited_ref=active_exited if pid == 1001 else passive_exited,
        ),
    )

    class _FakeClient:
        def __init__(self, base_url: str, token: str, **_kw: Any) -> None:
            self.base_url = base_url

        def undrain(self) -> dict[str, Any]:
            draining[0] = False
            return {"draining": False}

        def shutdown(self) -> dict[str, Any]:
            raise RuntimeError("shutdown endpoint timed out")

    term_calls: list[tuple[int, str]] = []

    def _terminate(pid: int, start: str, **_kw: Any) -> dict[str, Any]:
        term_calls.append((pid, start))
        passive_exited[0] = True
        return {"killed": True, "identity_verified": True, "exit_confirmed": True}

    monkeypatch.setattr(writer_reconcile, "BridgeClient", _FakeClient)
    monkeypatch.setattr(diagnostics, "terminate_pid_if_identity", _terminate)

    res = writer_reconcile.reconcile_writer(tmp_path)
    assert res["ok"] is True
    assert res["undrained_active"] is True
    assert res["retired_passive"]["method"] == "terminate"
    assert term_calls == [(2002, "134430942830221941")]
    assert not (tmp_path / "cutover.json").exists()


@pytest.mark.parametrize("case", [
    "live-orchestrator",
    "self-retirement",
    "publication-uncertain",
    "corrupt-breadcrumb",
    "live-previous",
    "draining-non-old-active",
    "foreign-port-listener",
    "passive-sessions-loaded",
    "passive-was-published",
    "extra-live-receipt",
    "cutover-locked",
])
def test_reconcile_writer_fails_closed_and_preserves_breadcrumb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    active = _active_row()
    prev = _active_row(pid=888, port=53970, generation=33, start="134431500000000001") if case == "live-previous" else None
    _write_table(tmp_path, active, previous=prev)
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")
    _write_cutover(
        tmp_path,
        old=_active_row(pid=777, port=53970, generation=29, start="134430818271121627"),
        new_port=63248,
        state="publication-uncertain" if case == "publication-uncertain" else "started",
        self_retirement=(case == "self-retirement"),
    )
    if case == "corrupt-breadcrumb":
        (tmp_path / "cutover.json").write_text("{broken", encoding="utf-8")
    if case == "extra-live-receipt":
        (tmp_path / "serving-launch-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.json").write_text(
            json.dumps({"launch_id": "a" * 32, "pid": 3003, "process_start_time": "134431500000000002"}),
            encoding="utf-8",
        )

    active_exited = [False]
    extra_exited = [False]
    starts = {
        1001: "134431568397396069",
        2002: "134430942830221941",
        3003: "134431500000000002",
        888: "134431500000000001",
    }

    core = Mock()
    core._pid_is_agent_bridge.return_value = True

    def _health(port: int, *, host: str = "127.0.0.1", require_ready: bool = True) -> dict[str, Any] | None:
        _ = (host, require_ready)
        if port == 53971:
            return _active_health(active, draining=(case == "draining-non-old-active"))
        if port == 63248:
            if case == "foreign-port-listener":
                return None
            if case == "passive-sessions-loaded":
                return _passive_health(active, pid=2002, sessions_loaded=True)
            if case == "passive-was-published":
                return _passive_health(active, pid=2002, sessions_loaded=False)
            return None
        return None

    core._service_health_on_port.side_effect = _health
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(
        breadcrumb, "owner_exited", lambda _rec: False if case == "live-orchestrator" else True,
    )
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: starts.get(pid))
    monkeypatch.setattr(
        writer_reconcile, "_port_is_listening", lambda _h, _p, **_k: case == "foreign-port-listener",
    )
    monkeypatch.setattr(
        publication_history,
        "never_published",
        lambda *_a, **_k: case != "passive-was-published",
    )
    monkeypatch.setattr(
        process_exit,
        "observe_original_exit",
        lambda pid, _start: False if pid in (1001, 888, 3003) else True,
    )
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(
            pid, start, exited_ref=active_exited if pid in (1001, 888) else extra_exited,
        ),
    )

    held: CutoverLock | None = None
    if case == "cutover-locked":
        held = CutoverLock(tmp_path)
        held.acquire(timeout=0.0)
    try:
        with pytest.raises(writer_reconcile.WriterReconcileError):
            writer_reconcile.reconcile_writer(tmp_path)
        assert (tmp_path / "cutover.json").exists()
    finally:
        if held is not None:
            held.release()


def test_reconcile_writer_refuses_predrain_undrain_and_preflights_extra_workers_before_undrain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-drain startup failure never reopens an operator drain, and extra live launch
    workers fail preflight BEFORE any undrain mutation runs."""
    active = _active_row()
    _write_table(tmp_path, active)
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")
    undrain_calls: list[str] = []

    core = Mock()
    core._pid_is_agent_bridge.return_value = True
    core._service_health_on_port.side_effect = (
        lambda port, **_k: _active_health(active, draining=True) if port == 53971 else None
    )
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "134431568397396069")
    monkeypatch.setattr(writer_reconcile, "_port_is_listening", lambda *_a, **_k: False)
    monkeypatch.setattr(writer_reconcile, "_pending_passive_process_exists", lambda *_a, **_k: False)
    monkeypatch.setattr(breadcrumb, "_record_age_seconds", lambda _rec: 600.0)
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(pid, start, exited_ref=[False]),
    )
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_a, **_k: False)

    class _SpyClient:
        def __init__(self, base_url: str, _token: str, **_kw: Any) -> None:
            self.base_url = base_url

        def undrain(self) -> dict[str, Any]:
            undrain_calls.append(self.base_url)
            return {"draining": False}

    monkeypatch.setattr(writer_reconcile, "BridgeClient", _SpyClient)

    # 1. state="started" (pre-drain failure) must NOT reopen admission on a draining active daemon.
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, state="started")
    with pytest.raises(writer_reconcile.WriterReconcileError, match="did not request predecessor drain"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert undrain_calls == []
    assert (tmp_path / "cutover.json").exists()

    # 2. state="draining" with an extra live launch worker must refuse BEFORE undraining!
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, state="draining")
    (tmp_path / "serving-launch-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.json").write_text(
        json.dumps({"launch_id": "b" * 32, "pid": 4004, "process_start_time": "134431500000000009"}),
        encoding="utf-8",
    )
    with pytest.raises(writer_reconcile.WriterReconcileError, match="another live serving-launch worker"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert undrain_calls == []
    assert (tmp_path / "cutover.json").exists()


def test_reconcile_writer_refuses_unverified_no_listener_new_pid_without_terminating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No-listener recorded new_pid refuses without calling terminate_pid_if_identity when
    live (or when birth token is missing and PID absence is not positively proven)."""
    active = _active_row()
    _write_table(tmp_path, active)
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")

    core = Mock()
    core._pid_is_agent_bridge.side_effect = lambda pid: pid == 1001
    core._service_health_on_port.side_effect = (
        lambda port, **_k: _active_health(active) if port == 53971 else None
    )
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "134431568397396069")
    monkeypatch.setattr(writer_reconcile, "_port_is_listening", lambda *_a, **_k: False)
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(pid, start, exited_ref=[False]),
    )
    term_spy = Mock()
    monkeypatch.setattr(diagnostics, "terminate_pid_if_identity", term_spy)

    # 1. Live recorded new_pid with birth token but no health listener -> refuse, zero termination!
    _write_cutover(
        tmp_path, old=active.copy(), new_port=63248, new_pid=2002, new_start="134430942830221941",
    )
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_a, **_k: False)
    with pytest.raises(writer_reconcile.WriterReconcileError, match="without verified worker health"):
        writer_reconcile.reconcile_writer(tmp_path)
    term_spy.assert_not_called()
    assert (tmp_path / "cutover.json").exists()

    # 2. Missing birth token + ambiguous _pid_alive (None) even when _pid_is_agent_bridge is False -> refuse!
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, new_pid=2002, new_start=None)
    monkeypatch.setattr(diagnostics, "_pid_alive", lambda _pid: None)
    with pytest.raises(writer_reconcile.WriterReconcileError, match="PID absence is unconfirmed"):
        writer_reconcile.reconcile_writer(tmp_path)
    term_spy.assert_not_called()
    assert (tmp_path / "cutover.json").exists()


def test_reconcile_writer_handles_pid_reuse_clear_failure_and_cli_credential_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """PID reuse on an exited receipt succeeds via observe_original_exit, clear_breadcrumb failure
    raises WriterReconcileError, and missing auth.yaml returns structured JSON from the CLI."""
    active = _active_row()
    _write_table(tmp_path, active)
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, state="draining")
    reused_receipt = tmp_path / "serving-launch-cccccccccccccccccccccccccccccccc.json"
    reused_receipt.write_text(
        json.dumps({"launch_id": "c" * 32, "pid": 5005, "process_start_time": "134430000000000001"}),
        encoding="utf-8",
    )

    core = Mock()
    core._pid_is_agent_bridge.return_value = True
    core._json_out.side_effect = lambda payload: print(json.dumps(payload))
    core._service_health_on_port.side_effect = (
        lambda port, **_k: _active_health(active, draining=True) if port == 53971 else None
    )
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(writer_reconcile, "config_dir", lambda: str(tmp_path))
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "134431568397396069")
    monkeypatch.setattr(writer_reconcile, "_port_is_listening", lambda *_a, **_k: False)
    monkeypatch.setattr(writer_reconcile, "_pending_passive_process_exists", lambda *_a, **_k: False)
    monkeypatch.setattr(breadcrumb, "_record_age_seconds", lambda _rec: 600.0)
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(pid, start, exited_ref=[False]),
    )
    # observe_original_exit proves pid 5005 exited even if PID 5005 was reused!
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda pid, _s: pid == 5005)

    # 1. Missing auth.yaml -> CLI emits structured JSON failure and exits 1 (no traceback).
    with pytest.raises(SystemExit) as exc_info:
        writer_reconcile.reconcile_writer_cli(argparse.Namespace(json=True))
    assert exc_info.value.code == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["ok"] is False and "credential" in err_payload["error"].lower()

    # 2. Failed clear_breadcrumb raises WriterReconcileError instead of reporting ok=True.
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")
    core._service_health_on_port.side_effect = (
        lambda port, **_k: _active_health(active, draining=False) if port == 53971 else None
    )
    real_clear = breadcrumb.clear_breadcrumb
    monkeypatch.setattr(breadcrumb, "clear_breadcrumb", lambda _root: False)
    with pytest.raises(writer_reconcile.WriterReconcileError, match="failed to clear"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert not reused_receipt.exists()

    # 3. With real clear_breadcrumb restored, reconciliation succeeds cleanly.
    monkeypatch.setattr(breadcrumb, "clear_breadcrumb", real_clear)
    res = writer_reconcile.reconcile_writer(tmp_path)
    assert res["ok"] is True and res["breadcrumb_cleared"] is True
    assert not (tmp_path / "cutover.json").exists()


def test_reconcile_writer_handles_pending_launch_delayed_receipt_and_route_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuses clearance when a detached successor may still be starting, when a delayed
    serving-launch receipt appears during cleanup, or when active.json changes during the
    final health probe."""
    active = _active_row()
    _write_table(tmp_path, active)
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")

    core = Mock()
    core._pid_is_agent_bridge.return_value = True
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "134431568397396069")
    monkeypatch.setattr(writer_reconcile, "_port_is_listening", lambda *_a, **_k: False)
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(pid, start, exited_ref=[False]),
    )
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_a, **_k: False)

    # 1. Pre-receipt pending launch: unknown new_pid with fresh breadcrumb refuses!
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, new_pid=None)
    core._service_health_on_port.side_effect = (
        lambda port, **_k: _active_health(active) if port == 53971 else None
    )
    monkeypatch.setattr(writer_reconcile, "_pending_passive_process_exists", lambda *_a, **_k: False)
    monkeypatch.setattr(breadcrumb, "_record_age_seconds", lambda _rec: 15.0)
    with pytest.raises(writer_reconcile.WriterReconcileError, match="too fresh"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert (tmp_path / "cutover.json").exists()

    # Even if aged, a live detached passive worker process for new_port refuses!
    monkeypatch.setattr(breadcrumb, "_record_age_seconds", lambda _rec: 600.0)
    monkeypatch.setattr(writer_reconcile, "_pending_passive_process_exists", lambda *_a, **_k: True)
    with pytest.raises(writer_reconcile.WriterReconcileError, match="still starting"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert (tmp_path / "cutover.json").exists()
    monkeypatch.setattr(writer_reconcile, "_pending_passive_process_exists", lambda *_a, **_k: False)

    # 2. Delayed receipt published during the final health probe is caught under routing_lock!
    delayed_receipt = tmp_path / "serving-launch-dddddddddddddddddddddddddddddddd.json"
    calls = [0]

    def _health_publishes_delayed_receipt(port: int, **_k: Any) -> dict[str, Any] | None:
        if port != 53971:
            return None
        calls[0] += 1
        if calls[0] == 2:
            delayed_receipt.write_text(
                json.dumps({"launch_id": "d" * 32, "pid": 6006, "process_start_time": "134431599999999999"}),
                encoding="utf-8",
            )
        return _active_health(active)

    core._service_health_on_port.side_effect = _health_publishes_delayed_receipt
    with pytest.raises(writer_reconcile.WriterReconcileError, match="another live serving-launch worker"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert (tmp_path / "cutover.json").exists()
    delayed_receipt.unlink()

    # 3. Direct service start changing active.json during the final health probe is caught!
    calls[0] = 0

    def _health_mutates_route(port: int, **_k: Any) -> dict[str, Any] | None:
        if port != 53971:
            return None
        calls[0] += 1
        if calls[0] == 2:
            _write_table(tmp_path, _active_row(pid=9999, port=53972, generation=35, start="134431600000000000"))
        return _active_health(active)

    core._service_health_on_port.side_effect = _health_mutates_route
    with pytest.raises(writer_reconcile.WriterReconcileError, match="active routing changed"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert (tmp_path / "cutover.json").exists()


def test_reconcile_writer_rejects_malformed_drain_marker_legacy_old_and_wraps_undrain_and_shutdown_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Rejects non-boolean predecessor_drain_requested and birthless old rows, wraps
    BridgeClientError from undrain into JSON output, and checks native passive exit even
    when the shutdown HTTP request raises."""
    from agent_bridge.client import BridgeClientError

    active = _active_row()
    _write_table(tmp_path, active)
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")

    core = Mock()
    core._pid_is_agent_bridge.return_value = True
    core._json_out.side_effect = lambda payload: print(json.dumps(payload))
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(writer_reconcile, "config_dir", lambda: str(tmp_path))
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(
        diagnostics, "process_start_time", lambda pid: "134431568397396069" if pid == 1001 else "134430942830221941",
    )
    monkeypatch.setattr(writer_reconcile, "_port_is_listening", lambda *_a, **_k: False)
    monkeypatch.setattr(writer_reconcile, "_pending_passive_process_exists", lambda *_a, **_k: False)
    monkeypatch.setattr(breadcrumb, "_record_age_seconds", lambda _rec: 600.0)
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_a, **_k: False)

    # 1. Non-boolean predecessor_drain_requested ("false") refuses before any undrain.
    rec = _write_cutover(tmp_path, old=active.copy(), new_port=63248, state="draining")
    rec["predecessor_drain_requested"] = "false"
    (tmp_path / "cutover.json").write_text(json.dumps(rec), encoding="utf-8")
    core._service_health_on_port.side_effect = (
        lambda port, **_k: _active_health(active, draining=True) if port == 53971 else None
    )
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(pid, start, exited_ref=[False]),
    )
    with pytest.raises(writer_reconcile.WriterReconcileError, match="malformed"):
        writer_reconcile.reconcile_writer(tmp_path)

    # 2. Legacy old row without process_start_time refuses undrain.
    legacy_old = {k: v for k, v in active.items() if k != "process_start_time"}
    _write_cutover(tmp_path, old=legacy_old, new_port=63248, state="draining")
    with pytest.raises(writer_reconcile.WriterReconcileError, match="does not match this cutover"):
        writer_reconcile.reconcile_writer(tmp_path)

    # 3. Rejected undrain (HTTP 401 -> BridgeClientError) returns structured JSON via CLI.
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, state="draining")

    class _UnauthorizedClient:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        def undrain(self) -> dict[str, Any]:
            raise BridgeClientError(401, "Unauthorized")

    monkeypatch.setattr(writer_reconcile, "BridgeClient", _UnauthorizedClient)
    with pytest.raises(SystemExit) as exc_info:
        writer_reconcile.reconcile_writer_cli(argparse.Namespace(json=True))
    assert exc_info.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and "401" in out["error"]

    # 4. Shutdown HTTP error after passive already exited confirms exit via passive_ref without terminate!
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, state="started")
    active_exited = [False]
    passive_exited = [False]
    core._service_health_on_port.side_effect = (
        lambda port, **_k: _active_health(active, draining=False)
        if port == 53971
        else (_passive_health(active, pid=2002) if port == 63248 and not passive_exited[0] else None)
    )
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(
            pid, start, exited_ref=active_exited if pid == 1001 else passive_exited,
        ),
    )

    class _DropOnShutdownClient:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        def shutdown(self) -> dict[str, Any]:
            passive_exited[0] = True
            raise ConnectionResetError("connection closed while exiting")

    term_spy = Mock()
    monkeypatch.setattr(writer_reconcile, "BridgeClient", _DropOnShutdownClient)
    monkeypatch.setattr(diagnostics, "terminate_pid_if_identity", term_spy)
    res = writer_reconcile.reconcile_writer(tmp_path)
    assert res["ok"] is True
    assert res["retired_passive"] == {
        "pid": 2002,
        "port": 63248,
        "method": "shutdown",
        "exit_confirmed": True,
    }
    term_spy.assert_not_called()


def test_reconcile_writer_rejects_live_unlisted_old_invalid_new_port_and_delayed_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuses live unlisted predecessor (old), refuses missing/invalid new_port, and
    fences delayed record_worker() launches after breadcrumb clearance."""
    import os

    from agent_bridge.serving_candidate import (
        mark_launches_reconciled_unlocked as real_mark,
        receipt_path,
        record_worker,
        register_pending_launch,
    )

    active = _active_row()
    _write_table(tmp_path, active)
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")

    core = Mock()
    core._pid_is_agent_bridge.return_value = True
    core._service_health_on_port.side_effect = (
        lambda port, **_k: _active_health(active) if port == 53971 else None
    )
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "134431568397396069")
    monkeypatch.setattr(writer_reconcile, "_port_is_listening", lambda *_a, **_k: False)
    monkeypatch.setattr(writer_reconcile, "_pending_passive_process_exists", lambda *_a, **_k: False)
    monkeypatch.setattr(breadcrumb, "_record_age_seconds", lambda _rec: 600.0)
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(pid, start, exited_ref=[False]),
    )

    # 1. Live unlisted old predecessor (pid 777 not in active.json active/previous) refuses!
    _write_cutover(tmp_path, old=_active_row(pid=777, port=53970, generation=29, start="134430818271121627"))
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda pid, _s: pid != 777)
    with pytest.raises(writer_reconcile.WriterReconcileError, match="retained predecessor"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert (tmp_path / "cutover.json").exists()

    # 2. Missing or invalid new_port with new_pid=None refuses!
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_a, **_k: True)
    for bad_port in (None, 0, "63248"):
        rec = _write_cutover(tmp_path, old=active.copy(), new_port=63248, new_pid=None)
        rec["new_port"] = bad_port
        (tmp_path / "cutover.json").write_text(json.dumps(rec), encoding="utf-8")
        with pytest.raises(writer_reconcile.WriterReconcileError, match="missing or invalid new_port"):
            writer_reconcile.reconcile_writer(tmp_path)
        assert (tmp_path / "cutover.json").exists()

    # 2b. Malformed non-null new_pid ("2002", 0, False, -1) refuses before probing!
    for bad_pid in ("2002", 0, False, -1):
        rec = _write_cutover(tmp_path, old=active.copy(), new_port=63248, new_pid=None)
        rec["new_pid"] = bad_pid
        (tmp_path / "cutover.json").write_text(json.dumps(rec), encoding="utf-8")
        with pytest.raises(writer_reconcile.WriterReconcileError, match="malformed new_pid"):
            writer_reconcile.reconcile_writer(tmp_path)
        assert (tmp_path / "cutover.json").exists()

    # 3. Fence-publication failure MUST preserve cutover.json on disk!
    delayed_id = "e" * 32
    register_pending_launch(tmp_path, delayed_id)
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, new_pid=None)
    monkeypatch.setattr(
        writer_reconcile,
        "mark_launches_reconciled_unlocked",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(writer_reconcile.WriterReconcileError, match="failed to persist delayed-launch fence"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert (tmp_path / "cutover.json").exists()

    # 4. Once reconciled, an abandoned worker from launch A is rejected even AFTER a new
    #    deployment writes a new cutover.json and registers launch B!
    monkeypatch.setattr(writer_reconcile, "mark_launches_reconciled_unlocked", real_mark)
    res = writer_reconcile.reconcile_writer(tmp_path)
    assert res["ok"] is True and res["breadcrumb_cleared"] is True

    next_launch_id = "f" * 32
    _write_cutover(tmp_path, old=active.copy(), new_port=63249, new_pid=None)
    register_pending_launch(tmp_path, next_launch_id)

    monkeypatch.setattr(os, "getpid", lambda: 7007)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "134431777777777777")
    with pytest.raises(serving_reconcile.ServingReconcileError, match="no longer pending"):
        record_worker(tmp_path, delayed_id)
    assert not receipt_path(tmp_path, delayed_id).exists()

    # The newly registered launch B is still accepted cleanly.
    record_worker(tmp_path, next_launch_id)
    assert receipt_path(tmp_path, next_launch_id).exists()


def test_reconcile_writer_rechecks_identity_before_shutdown_and_undrain_on_port_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Port reuse before shutdown or undrain refuses without sending HTTP control, and an
    already-exited passive skips shutdown cleanly."""
    active = _active_row()
    _write_table(tmp_path, active)
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, state="draining")

    active_exited = [False]
    passive_exited = [False]
    passive_probes = [0]
    active_probes = [0]
    http_calls: list[tuple[str, str]] = []

    core = Mock()
    core._pid_is_agent_bridge.return_value = True

    class _SpyClient:
        def __init__(self, base_url: str, _token: str, **_kw: Any) -> None:
            self.base_url = base_url

        def shutdown(self) -> dict[str, Any]:
            http_calls.append(("shutdown", self.base_url))
            passive_exited[0] = True
            return {"ok": True}

        def undrain(self) -> dict[str, Any]:
            http_calls.append(("undrain", self.base_url))
            return {"draining": False}

    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(writer_reconcile, "BridgeClient", _SpyClient)
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(
        diagnostics, "process_start_time", lambda pid: "134431568397396069" if pid == 1001 else "134430942830221941",
    )
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(
            pid, start, exited_ref=active_exited if pid == 1001 else passive_exited,
        ),
    )

    # 1. Port 63248 reused by replacement PID 9090 between initial probe and shutdown recheck!
    def _health_passive_reused(port: int, **_k: Any) -> dict[str, Any] | None:
        if port == 53971:
            return _active_health(active, draining=True)
        if port == 63248:
            passive_probes[0] += 1
            return _passive_health(active, pid=2002 if passive_probes[0] == 1 else 9090)
        return None

    core._service_health_on_port.side_effect = _health_passive_reused
    with pytest.raises(writer_reconcile.WriterReconcileError, match="changed before shutdown"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert http_calls == []
    assert (tmp_path / "cutover.json").exists()

    # 2. Passive already exited before shutdown -> skips HTTP shutdown; active port reused
    #    by replacement PID 8080 before undrain -> refuses WITHOUT calling undrain!
    passive_probes[0] = 0
    active_probes[0] = 0

    def _health_active_reused(port: int, **_k: Any) -> dict[str, Any] | None:
        if port == 53971:
            active_probes[0] += 1
            if active_probes[0] == 1:
                return _active_health(active, draining=True)
            replaced = _active_row(pid=8080, port=53971, generation=35, start="134431808080808080")
            return _active_health(replaced, draining=True)
        if port == 63248:
            passive_probes[0] += 1
            if passive_probes[0] == 1:
                return _passive_health(active, pid=2002)
            passive_exited[0] = True
            return None
        return None

    core._service_health_on_port.side_effect = _health_active_reused
    with pytest.raises(writer_reconcile.WriterReconcileError, match="changed before undrain"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert http_calls == []
    assert (tmp_path / "cutover.json").exists()


def test_deploy_cli_rejects_incompatible_reconcile_writer_flag_combinations() -> None:
    parser = argparse.ArgumentParser()
    venue_cli.add_deploy_cutover_flags(parser, include_recover=True)
    for extra in (
        ["--force"],
        ["--recover"],
        ["--reconcile-serving"],
        ["--probe-serving"],
        ["--probe-adoption"],
        ["--probe-native-owner"],
        ["--require-live-predecessor"],
    ):
        args = parser.parse_args(["--reconcile-writer", *extra])
        with pytest.raises(ValueError, match="writer reconciliation cannot be combined"):
            venue_cli._cmd_deploy(args)
    for dry_flag in ("--dry-run", "-n"):
        args = parser.parse_args([dry_flag])
        with pytest.raises(ValueError, match="--dry-run/-n on deploy requires --reconcile-writer"):
            venue_cli._cmd_deploy(args)


def test_reconcile_writer_rejects_late_legacy_receipt_published_after_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mixed-version regression: a delayed pre-change worker publishing a receipt after final
    inventory without updating serving-launches.revision.json or acquiring routing_lock must
    prevent breadcrumb clearance."""
    from agent_bridge.serving_candidate import (
        mark_launches_reconciled_unlocked as real_mark,
    )

    active = _active_row()
    _write_table(tmp_path, active)
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, new_pid=None, state="started")
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")

    core = Mock()
    core._pid_is_agent_bridge.return_value = True
    core._service_health_on_port.side_effect = (
        lambda port, **_k: _active_health(active) if port == 53971 else None
    )
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "134431568397396069")
    monkeypatch.setattr(writer_reconcile, "_port_is_listening", lambda *_a, **_k: False)
    monkeypatch.setattr(writer_reconcile, "_pending_passive_process_exists", lambda *_a, **_k: False)
    monkeypatch.setattr(breadcrumb, "_record_age_seconds", lambda _rec: 900.0)
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(pid, start, exited_ref=[False]),
    )

    late_receipt = tmp_path / "serving-launch-99999999999999999999999999999999.json"

    def _mark_with_concurrent_legacy_receipt(root: Path, expected_rev: int) -> None:
        # Pre-change worker writes its receipt directly without touching revision state.
        late_receipt.write_text(
            json.dumps({
                "launch_id": "99999999999999999999999999999999",
                "pid": 8888,
                "process_start_time": "134431999999999999",
            }),
            encoding="utf-8",
        )
        real_mark(root, expected_rev)

    monkeypatch.setattr(
        writer_reconcile,
        "mark_launches_reconciled_unlocked",
        _mark_with_concurrent_legacy_receipt,
    )

    from contextlib import contextmanager
    from zdd import routing

    in_routing_lock = [False]
    scan_lock_states: list[bool] = []
    real_lock = routing.routing_lock
    real_scan = writer_reconcile._find_launch_receipt_names

    @contextmanager
    def _tracking_lock(*a: Any, **kw: Any) -> Any:
        with real_lock(*a, **kw):
            in_routing_lock[0] = True
            try:
                yield
            finally:
                in_routing_lock[0] = False

    def _tracking_scan(r: Path) -> list[str]:
        scan_lock_states.append(in_routing_lock[0])
        return real_scan(r)

    monkeypatch.setattr(routing, "routing_lock", _tracking_lock)
    monkeypatch.setattr(writer_reconcile, "_find_launch_receipt_names", _tracking_scan)

    with pytest.raises(writer_reconcile.WriterReconcileError, match="late serving-launch receipt"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert (tmp_path / "cutover.json").exists()
    assert late_receipt.exists()
    # Directory scan ran strictly outside routing_lock.
    assert scan_lock_states == [False]


def test_reconcile_writer_dry_run_previews_plan_without_mutating_state_or_daemons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """`deploy --reconcile-writer --dry-run`/`-n` reports the verified reconciliation plan
    without daemon control, termination, receipt unlinking, lock/fence writes, or clearance."""
    active = _active_row()
    _write_table(tmp_path, active)
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, state="draining")
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")
    receipt = tmp_path / "serving-launch-6167ebd4f661413993094b933bd983d5.json"
    receipt.write_text(
        json.dumps({
            "launch_id": "6167ebd4f661413993094b933bd983d5",
            "pid": 2002,
            "process_start_time": "134430942830221941",
        }),
        encoding="utf-8",
    )

    core = Mock()
    core._pid_is_agent_bridge.return_value = True
    core._json_out.side_effect = lambda obj: print(json.dumps(obj))
    core._service_health_on_port.side_effect = (
        lambda port, **_k: _active_health(active, draining=True)
        if port == 53971
        else (_passive_health(active, pid=2002) if port == 63248 else None)
    )
    client_spy = Mock(side_effect=AssertionError("dry-run must not send HTTP control"))
    term_spy = Mock(side_effect=AssertionError("dry-run must not terminate processes"))
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(writer_reconcile, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(writer_reconcile, "BridgeClient", client_spy)
    monkeypatch.setattr(diagnostics, "terminate_pid_if_identity", term_spy)
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(
        diagnostics,
        "process_start_time",
        lambda pid: "134431568397396069" if pid == 1001 else "134430942830221941",
    )
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(pid, start, exited_ref=[False]),
    )

    files_before = sorted(p.name for p in tmp_path.iterdir())
    parser = argparse.ArgumentParser()
    venue_cli.add_deploy_cutover_flags(parser, include_recover=True)

    for argv in (
        ["--reconcile-writer", "--dry-run", "--json"],
        ["--reconcile-writer", "-n", "--json"],
    ):
        args = parser.parse_args(argv)
        with pytest.raises(SystemExit) as exc_info:
            venue_cli._cmd_deploy(args)
        assert exc_info.value.code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["dry_run"] is True
        assert payload["reconciled"] is False
        assert payload["breadcrumb_cleared"] is False
        assert payload["planned_undrain_active"] is True
        assert payload["planned_retire_passive"] == {"pid": 2002, "port": 63248}
        assert payload["planned_clean_receipts"] == [receipt.name]
        assert payload["planned_clear_breadcrumb"] is True

    # Human output mode works too and leaves disk untouched.
    args_text = parser.parse_args(["--reconcile-writer", "-n"])
    with pytest.raises(SystemExit) as exc_info:
        venue_cli._cmd_deploy(args_text)
    assert exc_info.value.code == 0
    assert "[DRY-RUN]" in capsys.readouterr().out

    client_spy.assert_not_called()
    term_spy.assert_not_called()
    assert sorted(p.name for p in tmp_path.iterdir()) == files_before
    assert not (tmp_path / "serving-launches.revision.json").exists()


@pytest.mark.parametrize(
    ("exited_id", "current_id"),
    [
        ("00000000000000000000000000000001", "ffffffffffffffffffffffffffffffff"),
        ("ffffffffffffffffffffffffffffffff", "00000000000000000000000000000001"),
    ],
)
def test_reconcile_writer_ignores_exited_reused_pid_receipt_in_both_filename_orderings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exited_id: str, current_id: str,
) -> None:
    """Identity-confirmed exited receipts for a reused passive PID do not cause
    filename-order-dependent refusals when the current receipt matches."""
    active = _active_row()
    _write_table(tmp_path, active)
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, state="started")
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")

    stale_birth = "134430000000000000"
    current_birth = "134430942830221941"
    stale_path = tmp_path / f"serving-launch-{exited_id}.json"
    current_path = tmp_path / f"serving-launch-{current_id}.json"
    stale_path.write_text(
        json.dumps({"launch_id": exited_id, "pid": 2002, "process_start_time": stale_birth}),
        encoding="utf-8",
    )
    current_path.write_text(
        json.dumps({"launch_id": current_id, "pid": 2002, "process_start_time": current_birth}),
        encoding="utf-8",
    )

    active_exited = [False]
    passive_exited = [False]

    class _ShutdownClient:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        def shutdown(self) -> dict[str, Any]:
            passive_exited[0] = True
            return {"ok": True}

    core = Mock()
    core._pid_is_agent_bridge.return_value = True
    core._service_health_on_port.side_effect = (
        lambda port, **_k: _active_health(active)
        if port == 53971
        else (_passive_health(active, pid=2002) if port == 63248 and not passive_exited[0] else None)
    )
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(writer_reconcile, "BridgeClient", _ShutdownClient)
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(
        diagnostics,
        "process_start_time",
        lambda pid: "134431568397396069" if pid == 1001 else current_birth,
    )
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(
            pid, start, exited_ref=active_exited if pid == 1001 else passive_exited,
        ),
    )
    monkeypatch.setattr(
        process_exit,
        "observe_original_exit",
        lambda pid, start: (pid == 2002 and start == stale_birth)
        or (pid == 2002 and start == current_birth and passive_exited[0]),
    )

    res = writer_reconcile.reconcile_writer(tmp_path)
    assert res["ok"] is True
    assert res["breadcrumb_cleared"] is True
    assert sorted(res["cleaned_receipts"]) == sorted([stale_path.name, current_path.name])
    assert not stale_path.exists() and not current_path.exists()


@pytest.mark.parametrize("bad_state", [[], {}, 42, True])
def test_reconcile_writer_cli_rejects_non_string_breadcrumb_state_as_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], bad_state: Any,
) -> None:
    """Malformed non-string breadcrumb states (e.g. [] or {}) must produce a structured
    WriterReconcileError JSON refusal rather than an unhandled TypeError traceback."""
    rec = _write_cutover(tmp_path, old=_active_row(), new_port=63248, state="started")
    rec["state"] = bad_state
    (tmp_path / "cutover.json").write_text(json.dumps(rec), encoding="utf-8")

    core = Mock()
    core._json_out.side_effect = lambda obj: print(json.dumps(obj))
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(writer_reconcile, "config_dir", lambda: tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        writer_reconcile.reconcile_writer_cli(argparse.Namespace(json=True))
    assert exc_info.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert "unsupported cutover breadcrumb state" in out["error"]


def test_pending_passive_process_exists_distinguishes_unknown_from_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing/denied cmdline on a potentially relevant same-owner worker returns None (unknown)
    and blocks clearance of an aged breadcrumb with new_pid=None, while unrelated inaccessible
    processes (foreign users, OS-protected PPL, non-Python/bridge apps) are not blockers."""
    import os
    import psutil

    # Restore the real scanner (overriding the module autouse fixture).
    real_scanner = _REAL_PENDING_PASSIVE_SCANNER
    monkeypatch.setattr(writer_reconcile, "_pending_passive_process_exists", real_scanner)

    class _FakeProc:
        def __init__(
            self,
            info: dict[str, Any],
            *,
            running: bool = True,
            access_denied: bool = False,
            no_such: bool = False,
        ) -> None:
            self._info = info
            self._running = running
            self._access_denied = access_denied
            self._no_such = no_such

        @property
        def info(self) -> dict[str, Any]:
            if self._no_such:
                raise psutil.NoSuchProcess(self._info.get("pid", 9999))
            if self._access_denied:
                raise psutil.AccessDenied(self._info.get("pid", 9999))
            return self._info

        def is_running(self) -> bool:
            return self._running

    class _SelfProc:
        def username(self) -> str:
            return "alice"

    monkeypatch.setattr(psutil, "Process", lambda _pid=None: _SelfProc())
    if hasattr(os, "geteuid"):
        monkeypatch.setattr(os, "geteuid", lambda: 1000)

    class _Uids:
        def __init__(self, uid: int) -> None:
            self.real = uid
            self.effective = uid

    # 1. Unrelated inaccessible processes (OS PPL with empty name/user/cmd, other-owner python,
    #    same-owner non-python app with missing cmdline, exited NoSuchProcess) -> False (absent).
    unrelated = [
        _FakeProc({"pid": 4, "name": "", "username": None, "uids": None, "cmdline": None}),
        _FakeProc({"pid": 500, "name": "python.exe", "username": "SYSTEM", "uids": _Uids(0), "cmdline": None}),
        _FakeProc({"pid": 600, "name": "chrome.exe", "username": "alice", "uids": _Uids(1000), "cmdline": None}),
        _FakeProc({"pid": 700, "name": "python.exe", "username": "alice", "uids": _Uids(1000), "cmdline": ["python", "-m", "http.server"]}),
        _FakeProc({"pid": 701, "name": "python.exe", "username": "alice", "uids": _Uids(1000), "cmdline": None}, no_such=True),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter(unrelated))
    assert real_scanner(63248, active_pid=1001) is False

    # 2. Same-owner Python process with missing/empty cmdline -> None (unknown)!
    same_owner_missing_cmd = [
        *unrelated,
        _FakeProc({"pid": 800, "name": "python.exe", "username": "alice", "uids": _Uids(1000), "cmdline": None}),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter(same_owner_missing_cmd))
    assert real_scanner(63248, active_pid=1001) is None

    # 3. Same-owner AccessDenied -> None (unknown), which blocks reconciliation of aged new_pid=None!
    denied_proc = [*unrelated, _FakeProc({"pid": 801}, access_denied=True)]
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter(denied_proc))
    assert real_scanner(63248, active_pid=1001) is None

    active = _active_row()
    _write_table(tmp_path, active)
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, new_pid=None, state="started")
    core = Mock()
    core._pid_is_agent_bridge.return_value = True
    core._service_health_on_port.side_effect = (
        lambda port, **_k: _active_health(active) if port == 53971 else None
    )
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "134431568397396069")
    monkeypatch.setattr(writer_reconcile, "_port_is_listening", lambda *_a, **_k: False)
    monkeypatch.setattr(breadcrumb, "_record_age_seconds", lambda _rec: 900.0)
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(pid, start, exited_ref=[False]),
    )
    with pytest.raises(writer_reconcile.WriterReconcileError, match="relevant process evidence unavailable"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert (tmp_path / "cutover.json").exists()

    # 4. Matching same-owner passive worker -> True even when another process is unknown!
    matching_plus_unknown = [
        *same_owner_missing_cmd,
        _FakeProc({
            "pid": 802,
            "name": "python.exe",
            "username": "alice",
            "uids": _Uids(1000),
            "cmdline": ["python.exe", "-m", "agent_bridge", "start", "--port", "63248", "--passive"],
        }),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter(matching_plus_unknown))
    assert real_scanner(63248, active_pid=1001) is True


def test_reconcile_writer_retry_after_fence_failure_rechecks_late_receipt_port_and_malformed_old(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers three fail-closed edge cases:
    1. Retry after a failed legacy reconciliation (when pending_enforced is already True)
       still runs post-fence outside-lock receipt checks and catches late legacy receipts.
    2. A foreign/unresponsive TCP listener occupying new_port after passive retirement
       blocks breadcrumb clearance.
    3. Malformed non-null predecessor rows (old=[], old={}, missing pid+port, or port-only
       colliding with active_ep.port) are rejected without clearing cutover.json.
    """
    from agent_bridge.serving_candidate import (
        mark_launches_reconciled_unlocked as real_mark,
        read_launch_state,
    )

    active = _active_row()
    _write_table(tmp_path, active)
    (tmp_path / "auth.yaml").write_text("token: test-bridge-token\n", encoding="utf-8")

    core = Mock()
    core._pid_is_agent_bridge.return_value = True
    core._service_health_on_port.side_effect = (
        lambda port, **_k: _active_health(active) if port == 53971 else None
    )
    monkeypatch.setattr(writer_reconcile, "_core", lambda: core)
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _rec: True)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "134431568397396069")
    monkeypatch.setattr(breadcrumb, "_record_age_seconds", lambda _rec: 900.0)
    monkeypatch.setattr(
        process_exit,
        "open_process",
        lambda pid, start, **_kw: _make_ref(pid, start, exited_ref=[False]),
    )

    # 1. Malformed or PID-less non-null predecessor rows (including port-only rows whose port
    #    refuses connections) are rejected before any mutation.
    bad_olds: tuple[Any, ...] = (
        [],
        {},
        {"bind": "127.0.0.1"},
        {"bind": "127.0.0.1", "port": 53970},
        {"port": "53970"},
        {"port": 53971},
    )
    for bad_old in bad_olds:
        rec = _write_cutover(tmp_path, old=active.copy(), new_port=63248, new_pid=None, state="started")
        rec["old"] = bad_old
        (tmp_path / "cutover.json").write_text(json.dumps(rec), encoding="utf-8")
        with pytest.raises(writer_reconcile.WriterReconcileError, match="retained predecessor"):
            writer_reconcile.reconcile_writer(tmp_path)
        assert (tmp_path / "cutover.json").exists()

    # 2. Failed legacy reconciliation publishes fence (pending_enforced=True); retry STILL
    #    catches a late legacy receipt published after inventory!
    _write_cutover(tmp_path, old=active.copy(), new_port=63248, new_pid=None, state="started")
    first_late = tmp_path / "serving-launch-11111111111111111111111111111111.json"
    second_late = tmp_path / "serving-launch-22222222222222222222222222222222.json"
    attempt = [0]

    def _mark_with_late_receipt(root: Path, expected_rev: int) -> None:
        attempt[0] += 1
        target = first_late if attempt[0] == 1 else second_late
        target.write_text(
            json.dumps({
                "launch_id": target.stem.removeprefix("serving-launch-"),
                "pid": 8880 + attempt[0],
                "process_start_time": f"13443199999999999{attempt[0]}",
            }),
            encoding="utf-8",
        )
        real_mark(root, expected_rev)

    monkeypatch.setattr(writer_reconcile, "mark_launches_reconciled_unlocked", _mark_with_late_receipt)
    with pytest.raises(writer_reconcile.WriterReconcileError, match="late serving-launch receipt"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert (tmp_path / "cutover.json").exists()
    assert read_launch_state(tmp_path)["pending_enforced"] is True

    # Mark first_late exited so the retry reaches fence publication and sees second_late.
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_a, **_k: True)
    with pytest.raises(writer_reconcile.WriterReconcileError, match="late serving-launch receipt"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert (tmp_path / "cutover.json").exists()
    assert second_late.exists()

    # 3. Foreign TCP listener occupying new_port after initial probe blocks clearance!
    second_late.unlink()
    monkeypatch.setattr(writer_reconcile, "mark_launches_reconciled_unlocked", real_mark)
    port_checks = [0]

    def _port_occupied_later(_host: str, port: int, **_k: Any) -> bool:
        if port != 63248:
            return False
        port_checks[0] += 1
        return port_checks[0] >= 2

    monkeypatch.setattr(writer_reconcile, "_port_is_listening", _port_occupied_later)
    with pytest.raises(writer_reconcile.WriterReconcileError, match="still occupied by an unverified listener"):
        writer_reconcile.reconcile_writer(tmp_path)
    assert (tmp_path / "cutover.json").exists()

    # 4. Non-boolean self_retirement (e.g. 1, "true") and requires_writer_reconciliation markers
    #    are rejected before any daemon control or breadcrumb clearance.
    for field, bad_val in (
        ("self_retirement", 1),
        ("self_retirement", "true"),
        ("requires_writer_reconciliation", "yes"),
    ):
        rec = _write_cutover(tmp_path, old=active.copy(), new_port=63248, new_pid=None, state="started")
        rec[field] = bad_val
        (tmp_path / "cutover.json").write_text(json.dumps(rec), encoding="utf-8")
        with pytest.raises(writer_reconcile.WriterReconcileError, match=f"{field} marker"):
            writer_reconcile.reconcile_writer(tmp_path)
        assert (tmp_path / "cutover.json").exists()


def test_port_is_listening_distinguishes_bound_and_unbound_loopback_ports() -> None:
    """Real loopback socket regression: Windows takes ~2s to deliver WSAECONNREFUSED (10061)
    on an unbound loopback port; the default timeout must observe refusal rather than timing
    out and falsely classifying a free port as occupied."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = int(srv.getsockname()[1])
        assert _REAL_PORT_IS_LISTENING("127.0.0.1", port) is True
    assert _REAL_PORT_IS_LISTENING("127.0.0.1", port) is False


