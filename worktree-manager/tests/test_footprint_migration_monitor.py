"""footprint migrate's status-monitor retirement: control-surface shutdown, then identity.

Each test uses a temporary runtime root and a loopback control server thread or
recorded fakes; no real monitor process is signalled.
"""
from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import footprint_migration_monitor as monitor
from worktree_manager import footprint_migration_processes as processes
from worktree_manager.footprint_migration_processes import ProcessInfo

PID = 4242
STARTED = 134412266812581255
TOKEN = str(STARTED)


class ControlServer:
    """A loopback control surface that records requests and answers ``shutdown``."""

    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.requests: list[dict[str, Any]] = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        connection, _ = self.sock.accept()
        with connection:
            data = b""
            while not data.endswith(b"\n"):
                chunk = connection.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.requests.append(json.loads(data))
            connection.sendall(json.dumps(self.answer).encode("utf-8") + b"\n")

    def close(self) -> None:
        self.sock.close()
        self.thread.join(timeout=5)


@pytest.fixture
def server() -> Iterator[ControlServer]:
    control = ControlServer({"result": {"shutdown": True, "already": False}})
    yield control
    control.close()


def routed(root: Path, port: int, *, pid: int = PID, started: str = TOKEN) -> Path:
    endpoint = {"bind": "127.0.0.1", "port": port, "pid": pid, "generation": 2,
                "process_start_time": started}
    table = root / monitor.ROUTING_DIR / "active.json"
    table.parent.mkdir(parents=True, exist_ok=True)
    table.write_text(json.dumps({"active": endpoint}), encoding="utf-8")
    (root / monitor.TOKEN_FILE).write_text("secret\n", encoding="utf-8")
    return root


class Process:
    """The holder's start ticks; ``exit_after`` reads later it reports a new process."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, exit_after: int | None) -> None:
        self.reads = 0
        self.exit_after = exit_after
        monkeypatch.setattr(processes, "start_ticks", self.ticks)
        monkeypatch.setattr(monitor, "_POLL_S", 0.0)

    def ticks(self, pid: int) -> int | None:
        self.reads += 1
        if self.exit_after is not None and self.reads > self.exit_after:
            return None
        return STARTED


class Terminations:
    def __init__(self) -> None:
        self.calls: list[tuple[int, str]] = []

    def __call__(self, pid: int, token: str, *, exit_timeout: float) -> dict[str, Any]:
        self.calls.append((pid, token))
        return {"killed": True, "identity_verified": True, "exit_confirmed": True}


def holder() -> ProcessInfo:
    return ProcessInfo(PID, None, "python.exe", "python -m agent_worktrees status-monitor",
                       started=STARTED)


def test_a_routed_monitor_retires_through_its_control_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: ControlServer,
) -> None:
    root = routed(tmp_path / "legacy", server.port)
    Process(monkeypatch, exit_after=2)
    terminate = Terminations()

    records = monitor.retire(
        [tmp_path / "missing", root], [holder()], grace=5,
        identity=lambda pid: TOKEN, terminate=terminate,
    )

    assert records == [{"pid": PID, "method": "shutdown", "exited": True}]
    assert server.requests == [
        {"version": 1, "token": "secret", "action": "shutdown", "payload": {}},
    ]
    assert terminate.calls == []


def test_a_monitor_that_outlives_its_grace_is_terminated_by_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: ControlServer,
) -> None:
    root = routed(tmp_path / "legacy", server.port)
    Process(monkeypatch, exit_after=None)
    terminate = Terminations()

    records = monitor.retire(
        [root], [holder()], grace=0, identity=lambda pid: TOKEN, terminate=terminate,
    )

    assert records == [{
        "pid": PID, "method": "terminated", "exited": True, "identityVerified": True,
        "shutdownAccepted": True,
    }]
    assert terminate.calls == [(PID, TOKEN)]


@pytest.mark.parametrize("record", ["other-pid", "other-start"])
def test_a_route_for_another_process_is_never_asked_to_shut_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: str,
) -> None:
    # Nothing listens on this port: a request to it would fail rather than be recorded.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    if record == "other-pid":
        root = routed(tmp_path / "legacy", port, pid=PID + 1)
    else:
        root = routed(tmp_path / "legacy", port, started="1")
    Process(monkeypatch, exit_after=None)
    terminate = Terminations()
    requests: list[tuple[str, int, str]] = []

    def request(host: str, port: int, token: str) -> dict[str, Any]:
        requests.append((host, port, token))
        return {"shutdown": True}

    records = monitor.retire(
        [root], [holder()], grace=0, identity=lambda pid: TOKEN, terminate=terminate,
        request=request,
    )

    assert requests == []
    assert records[0]["method"] == "terminated"
    assert terminate.calls == [(PID, TOKEN)]


def test_an_unreachable_control_surface_falls_back_to_identity_termination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = routed(tmp_path / "legacy", 1)
    Process(monkeypatch, exit_after=None)
    terminate = Terminations()

    def refused(host: str, port: int, token: str) -> dict[str, Any]:
        raise ConnectionRefusedError("refused")

    records = monitor.retire(
        [root], [holder()], grace=0, identity=lambda pid: TOKEN, terminate=terminate,
        request=refused,
    )

    assert records[0]["method"] == "terminated"
    assert records[0]["shutdownAccepted"] is False
    assert "ConnectionRefusedError" in records[0]["shutdownError"]


def test_without_a_process_identity_nothing_is_signalled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    Process(monkeypatch, exit_after=None)
    terminate = Terminations()
    unknown = ProcessInfo(PID, None, "python", "python -m agent_worktrees status-monitor")

    records = monitor.retire(
        [tmp_path], [unknown, holder()], grace=0, identity=lambda pid: None,
        terminate=terminate,
    )

    assert records == [
        {"pid": PID, "method": "identity-unavailable", "exited": False},
        {"pid": PID, "method": "identity-unavailable", "exited": False},
    ]
    assert terminate.calls == []


def test_a_monitor_that_already_exited_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    Process(monkeypatch, exit_after=0)
    terminate = Terminations()

    records = monitor.retire(
        [tmp_path], [holder()], grace=0, identity=lambda pid: TOKEN, terminate=terminate,
    )

    assert records == [{"pid": PID, "method": "already-exited", "exited": True}]
    assert terminate.calls == []


def test_a_reused_pid_is_never_signalled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The census saw the holder at STARTED; the PID now names another process whose
    # identity the census start would not match. Nothing is asked or terminated.
    root = routed(tmp_path / "legacy", 1, started="999")
    Process(monkeypatch, exit_after=None)
    terminate = Terminations()
    requests: list[tuple[str, int, str]] = []

    def request(host: str, port: int, token: str) -> dict[str, Any]:
        requests.append((host, port, token))
        return {"shutdown": True}

    records = monitor.retire(
        [root], [holder()], grace=0, identity=lambda pid: "999", terminate=terminate,
        request=request,
    )

    assert records == [{"pid": PID, "method": "identity-mismatch", "exited": False}]
    assert terminate.calls == []
    assert requests == []


def test_a_refused_termination_leaves_the_live_holder_unretired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    Process(monkeypatch, exit_after=None)
    monkeypatch.setattr(monitor, "_REQUEST_TIMEOUT_S", 0.0)
    calls: list[tuple[int, str]] = []

    def refused(pid: int, token: str, *, exit_timeout: float) -> dict[str, Any]:
        calls.append((pid, token))
        return {"killed": False, "identity_verified": False, "exit_confirmed": False}

    records = monitor.retire(
        [tmp_path], [holder()], grace=0, identity=lambda pid: TOKEN, terminate=refused,
    )

    assert calls == [(PID, TOKEN)]
    assert records == [
        {"pid": PID, "method": "terminated", "exited": False, "identityVerified": False},
    ]


def _write_monitor_routing(root: Path, pid: int, started: int) -> None:
    routing_dir = root / monitor.ROUTING_DIR
    routing_dir.mkdir(parents=True, exist_ok=True)
    (routing_dir / "active.json").write_text(
        json.dumps({
            "active": {
                "pid": pid,
                "process_start_time": str(started),
                "client_host": "127.0.0.1",
                "port": 49123,
            },
        }),
        encoding="utf-8",
    )


def test_post_update_legacy_daemon_reconciliation_retires_verified_legacy_monitor_and_ensures_replacement(
    tmp_path: Path,
) -> None:
    """Reconciliation retires only routing-verified legacy monitors, ensures replacement, and preserves legacy bridge."""
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    legacy_aw = home / ".agent-worktrees"
    legacy_bridge = home / ".agent-bridge"
    new_aw = suite / "apps" / "agent-worktrees"
    legacy_aw.mkdir(parents=True)
    legacy_bridge.mkdir(parents=True)
    new_aw.mkdir(parents=True)

    # 37260 is genuinely registered under legacy ~/.agent-worktrees/status-monitor-routing/active.json.
    _write_monitor_routing(legacy_aw, 37260, 100)
    # 21972 is genuinely registered in legacy ~/.agent-bridge/agent-bridge.pid.
    (legacy_bridge / "agent-bridge.pid").write_text("21972\n", encoding="utf-8")

    legacy_monitor = ProcessInfo(
        37260, 1,
        str(legacy_aw / "versions" / "1.47.4-dev1" / "Scripts" / "python.exe"),
        f'"{legacy_aw / "versions" / "1.47.4-dev1" / "Scripts" / "python.exe"}" -m agent_worktrees status-monitor',
        started=100,
    )
    # 39999 uses the legacy interpreter binary, but serves a different AGENT_HOME (not in legacy_aw routing).
    unrelated_legacy_interpreter_monitor = ProcessInfo(
        39999, 1,
        str(legacy_aw / "versions" / "1.47.4-dev1" / "Scripts" / "python.exe"),
        f'"{legacy_aw / "versions" / "1.47.4-dev1" / "Scripts" / "python.exe"}" -m agent_worktrees status-monitor',
        started=110,
    )
    legacy_bridge_proc = ProcessInfo(
        21972, 1,
        str(legacy_bridge / "versions" / "0.22.9-dev1" / "Scripts" / "python.exe"),
        f'"{legacy_bridge / "versions" / "0.22.9-dev1" / "Scripts" / "python.exe"}" -m agent_bridge start',
        started=150,
    )

    retired_calls: list[tuple[list[Path], list[int], float]] = []
    ensured_homes: list[Path] = []

    def fake_retire(
        roots: list[Path], holders: list[ProcessInfo], *, grace: float = 15.0,
    ) -> list[dict[str, Any]]:
        retired_calls.append((list(roots), [h.pid for h in holders], grace))
        return [{"pid": h.pid, "method": "shutdown", "exited": True} for h in holders]

    def record_ensured(target_home: Path) -> bool:
        ensured_homes.append(target_home)
        return True

    # Legacy-only census (no new monitor running): retires 37260, ignores unrelated 39999, ensures new monitor.
    report = monitor.reconcile_post_update_legacy_daemons(
        home,
        enumerator=lambda: [legacy_monitor, unrelated_legacy_interpreter_monitor, legacy_bridge_proc],
        retire_fn=fake_retire,
        ensure_new_monitor=record_ensured,
    )

    assert retired_calls == [([legacy_aw], [37260], monitor.POST_UPDATE_MONITOR_GRACE_S)]
    assert report["retired_monitors"] == [{"pid": 37260, "method": "shutdown", "exited": True}]
    assert report["remaining_monitors"] == []
    assert report["legacy_bridge_pids"] == [21972]
    assert report["replacement_monitor_ensured"] is True
    assert ensured_homes == [home]


def test_post_update_legacy_daemon_reconciliation_excludes_aliased_roots_and_aborts_on_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Indirect/aliased legacy roots and mid-run rollback to legacy must never retire monitors."""
    from worktree_manager import footprint_migration_copy as copying

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    legacy_aw = home / ".agent-worktrees"
    legacy_aw.mkdir(parents=True)
    _write_monitor_routing(legacy_aw, 48001, 200)
    active_monitor = ProcessInfo(
        48001, 1, "python", "python -m agent_worktrees status-monitor", started=200,
    )

    # 1. Alias/junction root (classify -> "indirect") is excluded from census and retirement.
    monkeypatch.setattr(copying, "classify", lambda p: "indirect" if p == legacy_aw else "missing")
    retired_alias: list[int] = []

    def retire_alias(
        _roots: list[Path], holders: list[ProcessInfo], **_kw: object,
    ) -> list[dict[str, Any]]:
        for h in holders:
            retired_alias.append(h.pid)
        return [{"pid": h.pid, "exited": True} for h in holders]

    report_alias = monitor.reconcile_post_update_legacy_daemons(
        home,
        enumerator=lambda: [active_monitor],
        retire_fn=retire_alias,
        ensure_new_monitor=lambda _h: True,
    )
    assert retired_alias == []
    assert report_alias["retired_monitors"] == []
    assert report_alias["replacement_monitor_ensured"] is False
    monkeypatch.undo()

    # 2. Selector flips to "legacy" (rollback) between initial check and retirement -> zero retirements.
    selector_reads = [True, False]
    retired_rollback: list[int] = []
    ensured_rollback: list[Path] = []

    def retire_rb(
        _roots: list[Path], holders: list[ProcessInfo], **_kw: object,
    ) -> list[dict[str, Any]]:
        for h in holders:
            retired_rollback.append(h.pid)
        return [{"pid": h.pid, "exited": True} for h in holders]

    def ensure_rb(target_home: Path) -> bool:
        ensured_rollback.append(target_home)
        return True

    report_rb = monitor.reconcile_post_update_legacy_daemons(
        home,
        enumerator=lambda: [active_monitor],
        retire_fn=retire_rb,
        is_new_selected=lambda _h: selector_reads.pop(0) if selector_reads else False,
        ensure_new_monitor=ensure_rb,
    )
    assert retired_rollback == []
    assert ensured_rollback == []
    assert report_rb["retired_monitors"] == []
    assert report_rb["replacement_monitor_ensured"] is False

    # 3. Failed replacement ensure leaves legacy monitor running; a subsequent update retries and retires it.
    events: list[str] = []
    ensure_outcomes = [False, True]

    def ensure_flaky(_h: Path) -> bool:
        ok = ensure_outcomes.pop(0)
        events.append(f"ensure:{ok}")
        return ok

    def retire_track(
        _roots: list[Path], holders: list[ProcessInfo], **_kw: object,
    ) -> list[dict[str, Any]]:
        for h in holders:
            events.append(f"retire:{h.pid}")
        return [{"pid": h.pid, "method": "shutdown", "exited": True} for h in holders]

    first = monitor.reconcile_post_update_legacy_daemons(
        home,
        enumerator=lambda: [active_monitor],
        retire_fn=retire_track,
        ensure_new_monitor=ensure_flaky,
    )
    assert first["replacement_monitor_failed"] is True
    assert first["replacement_monitor_ensured"] is False
    assert first["retired_monitors"] == []
    assert events == ["ensure:False"]

    second = monitor.reconcile_post_update_legacy_daemons(
        home,
        enumerator=lambda: [active_monitor],
        retire_fn=retire_track,
        ensure_new_monitor=ensure_flaky,
    )
    assert second["replacement_monitor_failed"] is False
    assert second["replacement_monitor_ensured"] is True
    assert second["retired_monitors"] == [{"pid": 48001, "method": "shutdown", "exited": True}]
    assert events == ["ensure:False", "ensure:True", "retire:48001"]


def test_ensure_selected_new_monitor_requires_ready_health_after_zero_exit_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """status-monitor-restart exiting 0 is not enough if the replacement monitor never becomes healthy."""
    import subprocess

    from worktree_manager import footprint_migration_services as services

    home = tmp_path / "home"
    new_aw = home / ".copilot-extensions" / "apps" / "agent-worktrees"
    launcher = new_aw / "versions" / "1.0.0" / "agent-worktrees.ps1"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(
        services, "side_launcher", lambda _h, _app, _side: (launcher, new_aw),
    )

    restarts: list[list[str]] = []

    def ok_restart(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        restarts.append(list(argv))
        return subprocess.CompletedProcess(argv, 0)

    # 1. Restart exits 0, but replacement monitor never publishes a healthy endpoint -> returns False.
    assert monitor._ensure_selected_new_monitor(
        home, ready_timeout=0.0, probe=lambda _root: False, run_restart=ok_restart,
    ) is False
    assert len(restarts) == 1

    # 2. Restart exits 0 and monitor becomes healthy on post-spawn probe -> returns True.
    probes = iter([False, True])
    assert monitor._ensure_selected_new_monitor(
        home, ready_timeout=1.0, probe=lambda _root: next(probes, True), run_restart=ok_restart,
    ) is True
    assert len(restarts) == 2

    # 3. Monitor already answers healthy -> returns True without spawning another restart.
    assert monitor._ensure_selected_new_monitor(
        home, ready_timeout=0.0, probe=lambda _root: True, run_restart=ok_restart,
    ) is True
    assert len(restarts) == 2

    # 4. _probe_monitor_ready requires full serving readiness (matching status_monitor_recovery_contract.serving_ready).
    import os

    routed(new_aw, 49123, pid=os.getpid(), started="300")

    def _make_health(payload: dict[str, Any]) -> monitor.Request:
        def _responder(_h: str, _p: int, _t: str) -> dict[str, Any]:
            return payload
        return _responder

    for non_ready in (
        {"status": "unavailable", "published": True, "worktrees": {"status": "ready"}, "repositories": {"admitting": True}},
        {"status": "draining", "published": True, "worktrees": {"status": "ready"}, "repositories": {"admitting": True}},
        {"status": "ready", "published": False, "worktrees": {"status": "ready"}, "repositories": {"admitting": True}},
        {"status": "ready", "published": True, "worktrees": {"status": "warming"}, "repositories": {"admitting": True}},
        {"status": "ready", "published": True, "worktrees": {"status": "ready"}, "repositories": {"admitting": False}},
    ):
        assert monitor._probe_monitor_ready(new_aw, request_health=_make_health(non_ready)) is False

    ready_payload = {
        "status": "ready",
        "published": True,
        "worktrees": {"status": "ready"},
        "repositories": {"admitting": True},
    }
    assert monitor._probe_monitor_ready(new_aw, request_health=_make_health(ready_payload)) is True

