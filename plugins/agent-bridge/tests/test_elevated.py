"""Smoke tests for the elevated sub-daemon launcher helpers (no UAC/Task Sched)."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

import pytest

from agent_bridge import elevated


def test_is_up_false_on_closed_port() -> None:
    # Pick an almost-certainly-free high port and confirm is_up reports down.
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    free_port = s.getsockname()[1]
    s.close()
    assert elevated.is_up(free_port, timeout=0.5) is False


def test_elevated_dir_under_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    ed = elevated.elevated_dir()
    assert ed == tmp_path / "elevated"
    assert ed.is_dir()


def test_read_token_none_when_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    assert elevated.read_token() is None


def test_constants(monkeypatch: pytest.MonkeyPatch) -> None:
    # TASK_NAME is a module-level constant baked in at import time from
    # AGENT_BRIDGE_INSTALL_DIR; a contained test run may set that var ambiently
    # for state isolation (a real non-legacy install root), so don't assume it
    # was unset before this module was first imported -- force the legacy case
    # explicitly instead, mirroring test_scoped_task_name's own reload pattern.
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)
    from importlib import reload

    module = reload(elevated)
    assert module.ELEVATED_PORT == 9281
    assert module.TASK_NAME == "agent-bridge-elevated"


def test_scoped_task_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(tmp_path / "cell"))
    from importlib import reload

    module = reload(elevated)
    assert module.TASK_NAME.startswith("agent-bridge-elevated-")
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)
    reload(module)


def test_discovered_port_reads_active_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # dotfiles #694: the sub-daemon advertises its OS-assigned ephemeral port via
    # its own routing table (<primary>/elevated/active.json); discovered_port
    # resolves it, and falls back to the legacy fixed port when none is published.
    import json as _json

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    ed = tmp_path / "elevated"
    ed.mkdir(parents=True, exist_ok=True)
    # No routing table yet -> legacy fixed-port fallback.
    assert elevated.discovered_port() == elevated.ELEVATED_PORT
    # Published ephemeral port -> discovered.
    (ed / "active.json").write_text(
        _json.dumps(
            {
                "active": {
                    "bind": "127.0.0.1", "port": 61234, "pid": 4242,
                    "version": "0.4.0", "generation": 3,
                },
                "epoch": "2026-07-31T00:00:00Z",
            }
        )
    )
    assert elevated.discovered_port() == 61234


def test_relay_spawn_command_shape() -> None:
    cmd = elevated.relay_spawn_command("SPO.Core", port=9281)
    assert cmd[1:] == [
        "-m", "agent_bridge", "acp-connect",
        "ws://127.0.0.1:9281/acp/SPO.Core", "--stdio",
    ]
    # First element is the interpreter that hosts agent_bridge.
    assert cmd[0].lower().endswith(("python", "python.exe", "python3"))


def test_relay_applicable_false_when_not_requires_admin() -> None:
    assert elevated.relay_applicable(False) is False


def test_relay_applicable_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys as _sys

    monkeypatch.setattr(_sys, "platform", "linux")
    assert elevated.relay_applicable(True) is False


def test_relay_applicable_true_on_windows_non_elevated(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys as _sys

    monkeypatch.setattr(_sys, "platform", "win32")
    monkeypatch.setattr(elevated, "is_process_elevated", lambda: False)
    assert elevated.relay_applicable(True) is True


def test_relay_not_applicable_when_already_elevated(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys as _sys

    monkeypatch.setattr(_sys, "platform", "win32")
    monkeypatch.setattr(elevated, "is_process_elevated", lambda: True)
    assert elevated.relay_applicable(True) is False


# -- Headless start / stop (scheduled-task lifecycle) ------------------------


def _record(sink: list[str] | dict[str, Any], key: str, result: Any = 0, value: Any = None) -> Any:
    """Record a stubbed call (list entry or dict item) and return ``result``."""
    if isinstance(sink, list):
        sink.append(key)
    else:
        sink[key] = value
    return result


def _stub_start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Stub disk/health side effects so ensure_running can run logic-only.

    is_up is driven by a mutable ``state["up"]`` flag (starts down; the test's
    _run_task/_run_elevated stub flips it up to satisfy the readiness poll), and
    read_token yields a token. _end_task is stubbed to a no-op so the zombie
    pre-clear never touches schtasks. Returns the shared state dict.
    """
    state = {"up": False}
    monkeypatch.setattr(elevated, "is_up", lambda *a, **k: state["up"])
    monkeypatch.setattr(
        elevated, "_health_state", lambda *a, **k: "up" if state["up"] else "down",
    )
    monkeypatch.setattr(elevated, "discovered_port", lambda *a, **k: 55555)
    monkeypatch.setattr(elevated, "read_token", lambda: "subtok")
    monkeypatch.setattr(elevated, "_seed_config", lambda port: tmp_path)
    monkeypatch.setattr(
        elevated, "_write_launcher", lambda ed, port: tmp_path / "launcher.cmd"
    )
    monkeypatch.setattr(elevated, "_end_task", lambda: 0)
    monkeypatch.setattr(elevated, "_task_headless", lambda: True)
    return state


def test_ensure_running_returns_token_when_already_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(elevated, "is_up", lambda *a, **k: True)
    monkeypatch.setattr(elevated, "read_token", lambda: "tok")
    called = {"elev": False, "run": False}
    monkeypatch.setattr(elevated, "_run_elevated", lambda s: called.__setitem__("elev", True))
    monkeypatch.setattr(elevated, "_run_task", lambda: called.__setitem__("run", True))
    assert elevated.ensure_running() == "tok"
    assert called == {"elev": False, "run": False}


def test_ensure_running_headless_when_task_registered(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _stub_start(monkeypatch, tmp_path)
    monkeypatch.setattr(elevated, "_task_registered", lambda: True)
    calls: list[str] = []

    def _run() -> Any:
        calls.append("run")
        state["up"] = True
        return 0

    monkeypatch.setattr(elevated, "_run_task", _run)
    monkeypatch.setattr(
        elevated, "_run_elevated",
        lambda s: _record(calls, "elevated"),
    )
    tok = elevated.ensure_running(wait=2.0)
    assert tok == "subtok"
    # Headless: schtasks /run only, NO elevated UAC bootstrap.
    assert calls == ["run"]


def test_ensure_running_clears_zombie_task(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Task registered but port down (zombie): the stale instance must be ended
    # before /run, and with no UAC bootstrap.
    state = _stub_start(monkeypatch, tmp_path)
    monkeypatch.setattr(elevated, "_task_registered", lambda: True)
    order: list[str] = []
    monkeypatch.setattr(elevated, "_end_task", lambda: _record(order, "end"))

    def _run() -> Any:
        order.append("run")
        state["up"] = True
        return 0

    monkeypatch.setattr(elevated, "_run_task", _run)
    monkeypatch.setattr(
        elevated, "_run_elevated",
        lambda s: _record(order, "elevated"),
    )
    tok = elevated.ensure_running(wait=2.0)
    assert tok == "subtok"
    assert order == ["end", "run"]


def test_ensure_running_registers_when_task_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _stub_start(monkeypatch, tmp_path)
    monkeypatch.setattr(elevated, "_task_registered", lambda: False)
    calls: list[str] = []
    monkeypatch.setattr(elevated, "_run_task", lambda: _record(calls, "run"))

    def _elev(s: Any) -> Any:
        calls.append("elevated")
        state["up"] = True
        return 0

    monkeypatch.setattr(elevated, "_run_elevated", _elev)
    monkeypatch.setattr(
        elevated, "_write_bootstrap",
        lambda ed, launcher, action: tmp_path / "bootstrap.cmd",
    )
    tok = elevated.ensure_running(wait=2.0)
    assert tok == "subtok"
    # First time: one elevated registration bootstrap, no headless /run.
    assert calls == ["elevated"]


def test_ensure_running_seeds_dynamic_port(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # dotfiles #694: the sub-daemon must bind an OS-assigned ephemeral port, so
    # ensure_running seeds config + launcher with port 0 (dynamic), never 9281.
    seen: dict[str, Any] = {}
    state = {"up": False}
    monkeypatch.setattr(elevated, "is_up", lambda *a, **k: state["up"])
    monkeypatch.setattr(elevated, "_health_state", lambda *a, **k: "down")
    monkeypatch.setattr(elevated, "discovered_port", lambda *a, **k: 55001)
    monkeypatch.setattr(elevated, "read_token", lambda: "subtok")
    monkeypatch.setattr(
        elevated, "_seed_config",
        lambda port: _record(seen, "seed", tmp_path, port),
    )
    monkeypatch.setattr(
        elevated, "_write_launcher",
        lambda ed, port: _record(seen, "launch", tmp_path / "launcher.cmd", port),
    )
    monkeypatch.setattr(elevated, "_end_task", lambda: 0)
    monkeypatch.setattr(elevated, "_task_registered", lambda: True)
    monkeypatch.setattr(elevated, "_task_headless", lambda: True)

    def _run() -> Any:
        state["up"] = True
        return 0

    monkeypatch.setattr(elevated, "_run_task", _run)
    tok = elevated.ensure_running(wait=2.0)
    assert tok == "subtok"
    assert seen == {"seed": 0, "launch": 0}


def test_ensure_running_reregisters_stale_non_headless_task(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # A task registered before the #933 headless fix runs launcher.cmd directly
    # (flashes a cmd window). ensure_running must re-register it via the elevated
    # bootstrap -- ending any stale instance first -- instead of just /run.
    state = _stub_start(monkeypatch, tmp_path)
    monkeypatch.setattr(elevated, "_task_registered", lambda: True)
    monkeypatch.setattr(elevated, "_task_headless", lambda: False)
    order: list[str] = []
    monkeypatch.setattr(elevated, "_end_task", lambda: _record(order, "end"))
    monkeypatch.setattr(elevated, "_run_task", lambda: _record(order, "run"))
    monkeypatch.setattr(
        elevated, "_write_bootstrap",
        lambda ed, launcher, action: tmp_path / "bootstrap.cmd",
    )

    def _elev(s: Any) -> Any:
        order.append("elevated")
        state["up"] = True
        return 0

    monkeypatch.setattr(elevated, "_run_elevated", _elev)
    tok = elevated.ensure_running(wait=2.0)
    assert tok == "subtok"
    # Re-register (no bare /run of the stale task); stale instance ended first.
    assert order == ["end", "elevated"]


def _flip_up_on_poll(state: dict[str, bool], after: int = 1) -> Any:
    """is_up stub: down for the first ``after`` calls, then up."""
    calls = {"n": 0}

    def _is_up(*_a: Any, **_k: Any) -> bool:
        calls["n"] += 1
        if calls["n"] > after:
            state["up"] = True
        return state["up"]

    return _is_up


def test_ensure_running_never_ends_a_busy_daemon(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # A daemon that accepts the connection but answers /health slowly is alive:
    # ending it would restart a slow startup from zero (restart cascade).
    state = _stub_start(monkeypatch, tmp_path)
    monkeypatch.setattr(elevated, "is_up", _flip_up_on_poll(state))
    monkeypatch.setattr(elevated, "_health_state", lambda *a, **k: "busy")
    monkeypatch.setattr(elevated, "_task_registered", lambda: True)
    order: list[str] = []
    monkeypatch.setattr(elevated, "_end_task", lambda: _record(order, "end"))
    monkeypatch.setattr(elevated, "_run_task", lambda: _record(order, "run"))
    monkeypatch.setattr(elevated, "_run_elevated", lambda s: _record(order, "elevated"))
    assert elevated.ensure_running(wait=5.0) == "subtok"
    assert order == []


def test_ensure_running_waits_for_launch_still_starting(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Nothing listens yet, but our last launch is inside its startup grace and
    # the task is still running: wait for it instead of /end + /run.
    state = _stub_start(monkeypatch, tmp_path)
    monkeypatch.setattr(elevated, "is_up", _flip_up_on_poll(state))
    monkeypatch.setattr(elevated, "_task_registered", lambda: True)
    monkeypatch.setattr(elevated, "_task_state", lambda: ("Running", None))
    elevated._record_launch()
    order: list[str] = []
    monkeypatch.setattr(elevated, "_end_task", lambda: _record(order, "end"))
    monkeypatch.setattr(elevated, "_run_task", lambda: _record(order, "run"))
    assert elevated.ensure_running(wait=5.0) == "subtok"
    assert order == []


@pytest.mark.parametrize("reason", ["grace-expired", "task-not-running", "already-published"])
def test_ensure_running_restarts_when_launch_is_not_starting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reason: str,
) -> None:
    import json as _json
    import os as _os
    import time as _time

    state = _stub_start(monkeypatch, tmp_path)
    monkeypatch.setattr(elevated, "_task_registered", lambda: True)
    monkeypatch.setattr(elevated, "_task_state", lambda: ("Running", None))
    ed = elevated.elevated_dir()
    now = _time.time()
    launched = now - 10
    if reason == "grace-expired":
        launched = now - elevated._DEFAULT_STARTUP_GRACE_SECONDS - 10
    elif reason == "task-not-running":
        # The task ran after our stamp and has exited.
        monkeypatch.setattr(elevated, "_task_state", lambda: ("Ready", now))
    else:
        (ed / "active.json").write_text("{}")
        _os.utime(ed / "active.json", (now, now))
    (ed / elevated._LAUNCH_STAMP).write_text(_json.dumps({"launched_at": launched}))
    order: list[str] = []
    monkeypatch.setattr(elevated, "_end_task", lambda: _record(order, "end"))

    def _run() -> Any:
        order.append("run")
        state["up"] = True
        return 0

    monkeypatch.setattr(elevated, "_run_task", _run)
    assert elevated.ensure_running(wait=2.0) == "subtok"
    assert order == ["end", "run"]


def test_startup_grace_grows_with_measured_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    import os as _os

    monkeypatch.delenv(elevated._STARTUP_GRACE_ENV, raising=False)
    ed = elevated.elevated_dir()
    elevated._record_launch(now=1000.0)
    elevated._note_ready(now=2000.0)  # startup took 1000s
    elevated._note_ready(now=9000.0)  # later observations don't re-measure
    # Normal shutdown rewrites active.json long after startup; that must not
    # be mistaken for a startup measurement.
    (ed / "active.json").write_text("{}")
    _os.utime(ed / "active.json", (50000.0, 50000.0))
    elevated._record_launch(now=60000.0)
    stamp = elevated._read_launch_stamp()
    assert stamp["longest_startup_seconds"] == pytest.approx(1000.0)
    assert elevated._startup_grace(stamp) == pytest.approx(2000.0)
    assert elevated._startup_grace({}) == elevated._DEFAULT_STARTUP_GRACE_SECONDS
    monkeypatch.setenv(elevated._STARTUP_GRACE_ENV, "42")
    assert elevated._startup_grace(stamp) == 42.0


def test_launch_not_yet_picked_up_by_task_is_still_starting(monkeypatch: pytest.MonkeyPatch) -> None:
    # Right after `schtasks /run` the task can still report Ready with an
    # older LastRunTime; that is not proof our launch already exited.
    elevated._record_launch(now=10_000.0)
    monkeypatch.setattr(elevated, "_task_state", lambda: ("Ready", 9_000.0))
    assert elevated._startup_in_progress(now=10_005.0) is True
    monkeypatch.setattr(elevated, "_task_state", lambda: ("Ready", 10_002.0))
    assert elevated._startup_in_progress(now=10_005.0) is False


@pytest.mark.parametrize("registered", [True, False])
def test_failed_dispatch_does_not_block_an_immediate_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, registered: bool,
) -> None:
    # A launch that never started must not leave a stamp that makes the next
    # caller wait out the startup grace.
    state = _stub_start(monkeypatch, tmp_path)
    monkeypatch.setattr(elevated, "_task_registered", lambda: registered)
    monkeypatch.setattr(elevated, "_task_state", lambda: None)  # unknown
    monkeypatch.setattr(
        elevated, "_write_bootstrap", lambda ed, launcher, action: tmp_path / "bootstrap.cmd",
    )
    rc = {"value": 1}
    launches: list[str] = []

    def _launch(*_a: Any) -> int:
        launches.append("launch")
        if rc["value"] == 0:
            state["up"] = True
        return rc["value"]

    monkeypatch.setattr(elevated, "_run_task", _launch)
    monkeypatch.setattr(elevated, "_run_elevated", _launch)
    with pytest.raises(RuntimeError, match="launch failed"):
        elevated.ensure_running(wait=2.0)
    assert elevated._read_launch_stamp() == {}
    rc["value"] = 0
    assert elevated.ensure_running(wait=2.0) == "subtok"
    assert launches == ["launch", "launch"]


def test_concurrent_callers_start_the_daemon_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import threading

    state = _stub_start(monkeypatch, tmp_path)
    monkeypatch.setattr(elevated, "_task_registered", lambda: True)
    monkeypatch.setattr(elevated, "_task_state", lambda: ("Running", None))
    order: list[str] = []
    monkeypatch.setattr(elevated, "_end_task", lambda: _record(order, "end"))

    def _run() -> Any:
        order.append("run")
        threading.Timer(1.5, lambda: state.__setitem__("up", True)).start()
        return 0

    monkeypatch.setattr(elevated, "_run_task", _run)
    results: list[str] = []
    threads = [
        threading.Thread(target=lambda: results.append(elevated.ensure_running(wait=10.0)))
        for _ in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert results == ["subtok", "subtok"]
    assert order == ["end", "run"]


def test_health_state_reports_busy_for_silent_listener() -> None:
    # A listener that accepts but never answers is "busy", not "down".
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        assert elevated._health_state(port, timeout=0.3) == "busy"
    finally:
        srv.close()
    # Windows retries a refused loopback connect for ~2s; use the real timeout.
    assert elevated._health_state(port, timeout=elevated._HEALTH_TIMEOUT) == "down"


def test_bootstrap_start_action_is_headless(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # The registration bootstrap must wrap the launcher in conhost --headless so
    # the /RL HIGHEST task never flashes a cmd console (#933).
    launcher = tmp_path / "launcher.cmd"
    bootstrap = elevated._write_bootstrap(tmp_path, launcher, action="start")
    body = bootstrap.read_text()
    assert "conhost.exe --headless cmd.exe /c" in body
    assert str(launcher) in body
    # The task action must NOT point straight at the bare .cmd.
    assert f'/tr "{launcher}"' not in body


def test_stop_is_headless_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(elevated, "_end_task", lambda: _record(calls, "end"))
    monkeypatch.setattr(elevated, "_run_elevated", lambda s: _record(calls, "elevated"))
    elevated.stop()
    assert calls == ["end"]  # no UAC


def test_stop_deregister_runs_elevated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []
    monkeypatch.setattr(elevated, "_end_task", lambda: _record(calls, "end"))
    monkeypatch.setattr(elevated, "_run_elevated", lambda s: _record(calls, "elevated"))
    monkeypatch.setattr(elevated, "elevated_dir", lambda: tmp_path)
    monkeypatch.setattr(
        elevated, "_write_bootstrap",
        lambda ed, launcher, action: tmp_path / "bootstrap.cmd",
    )
    elevated.stop(deregister=True)
    assert calls == ["end", "elevated"]


def test_launcher_passes_idle_shutdown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(elevated, "_venv_python", lambda: "py.exe")
    monkeypatch.setattr(elevated, "elevated_dir", lambda: tmp_path)
    launcher = elevated._write_launcher(tmp_path, 9281)
    body = launcher.read_text()
    assert f"--idle-shutdown {elevated.IDLE_SHUTDOWN_SECONDS}" in body
    assert "-m agent_bridge start --port 9281" in body


def test_seed_config_disables_credential_relay(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # The elevated sub-daemon must NOT host its own credential relay: it would
    # collide with (and evict) the primary daemon's relay on shared port 9857,
    # killing the primary. _seed_config seeds enable_credential_relay=False.
    import yaml as _yaml

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    ed = elevated._seed_config(elevated.ELEVATED_PORT)
    data = _yaml.safe_load((ed / "config.yaml").read_text())
    assert data["enable_credential_relay"] is False
    assert data["port"] == elevated.ELEVATED_PORT


def test_health_state_reports_busy_when_listener_drops_the_connection() -> None:
    # Accepted then closed before a status line: a live listener, not "down".
    import threading

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def _accept_and_drop() -> None:
        conn, _ = srv.accept()
        conn.recv(1024)
        conn.close()

    worker = threading.Thread(target=_accept_and_drop, daemon=True)
    worker.start()
    try:
        assert elevated._health_state(port, timeout=elevated._HEALTH_TIMEOUT) == "busy"
    finally:
        worker.join(5)
        srv.close()
