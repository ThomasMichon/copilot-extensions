"""A venue's forwarded bridge route is never taken over by a local daemon.

On a CodeSpace/container/SSH venue, the launcher points ``active.json`` at the
host bridge's forwarded port so the sessions there report to the host. A local
daemon started over that route publishes itself in its place: the sessions then
heartbeat the local daemon, and the host expires them while they keep running.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, NoReturn

import pytest

from agent_bridge import __main__ as _main
from agent_bridge import service_process_cli
from agent_bridge.self_retire import is_superseded

# Tests reach the CLI's private helpers through its module object.
m: Any = _main


def _route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, active: dict[str, Any]) -> None:
    (tmp_path / "config.yaml").write_text("port: 0\n", encoding="utf-8")
    (tmp_path / "active.json").write_text(json.dumps({"active": active}), encoding="utf-8")
    monkeypatch.setattr(m, "_INSTALL_DIR", str(tmp_path))


FORWARD = {"bind": "127.0.0.1", "port": 62254, "forwarded": True}
LEGACY_FORWARD = {"port": 62254}  # what launchers wrote before "bind"/"forwarded"
BOUND_PIDLESS = {"bind": "127.0.0.1", "port": 62254}
DAEMON = {"bind": "127.0.0.1", "port": 39881, "pid": 350677, "version": "0.4.4", "generation": 1}


def test_a_forwarded_route_is_recognized_and_resolved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for active in (FORWARD, LEGACY_FORWARD):
        _route(tmp_path, monkeypatch, active)
        assert m._active_endpoint_is_forward()
        assert m._service_port() == 62254  # not the default port


def test_a_daemon_published_route_is_not_a_forward(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _route(tmp_path, monkeypatch, DAEMON)
    assert not m._active_endpoint_is_forward()
    _route(tmp_path, monkeypatch, BOUND_PIDLESS)
    assert not m._active_endpoint_is_forward()
    (tmp_path / "active.json").unlink()
    assert not m._active_endpoint_is_forward()


def _ensure_setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, answers: list[bool]) -> list[object]:
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda *_a: None)
    monkeypatch.setattr(m, "_ENSURE_LOCK", str(tmp_path / ".ensure.lock"))
    monkeypatch.setattr(m, "_ENSURE_MARKER", str(tmp_path / ".ensure-attempt"))
    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    seq = iter(answers)
    monkeypatch.setattr(m, "_service_is_running", lambda: next(seq, False))
    spawned: list[object] = []
    monkeypatch.setattr(m, "_spawn_detached_daemon", lambda: spawned.append(1))
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: spawned.append("reconcile"))
    return spawned


def test_ensure_never_starts_a_daemon_over_a_forwarded_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _route(tmp_path, monkeypatch, FORWARD)
    spawned = _ensure_setup(monkeypatch, tmp_path, answers=[False] * 10)
    assert m._ensure_daemon() is False
    assert spawned == []
    assert "not starting a local daemon" in capsys.readouterr().err


def test_ensure_rides_out_a_blip_on_the_forward(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _route(tmp_path, monkeypatch, LEGACY_FORWARD)
    spawned = _ensure_setup(monkeypatch, tmp_path, answers=[False, False, True])
    assert m._ensure_daemon() is True
    assert spawned == []


def test_ensure_still_boots_a_local_daemon_without_a_forward(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _route(tmp_path, monkeypatch, BOUND_PIDLESS)
    spawned = _ensure_setup(monkeypatch, tmp_path, answers=[False, False, True])
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: False)
    monkeypatch.setattr(m, "_service_process_is_live", lambda: False)
    monkeypatch.setattr(m, "_acquire_ensure_lock", lambda: 7)
    monkeypatch.setattr(m, "_release_ensure_lock", lambda _fd: None)
    assert m._ensure_daemon() is True
    assert spawned == [1]


def test_ensure_rechecks_forward_after_lock_before_spawning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _route(tmp_path, monkeypatch, DAEMON)
    spawned = _ensure_setup(monkeypatch, tmp_path, answers=[False] * 10)
    released: list[int] = []
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: False)
    monkeypatch.setattr(m, "_service_process_is_live", lambda: False)

    def acquire() -> int:
        (tmp_path / "active.json").write_text(
            json.dumps({"active": FORWARD}), encoding="utf-8"
        )
        return 7

    monkeypatch.setattr(m, "_acquire_ensure_lock", acquire)
    monkeypatch.setattr(m, "_release_ensure_lock", released.append)
    assert m._ensure_daemon() is False
    assert spawned == []
    assert released == [7]


def test_the_retry_waits_back_off() -> None:
    assert list(service_process_cli._FORWARD_RETRY_DELAYS_S) == sorted(
        service_process_cli._FORWARD_RETRY_DELAYS_S
    )


def _superseded(active: dict[str, Any], *, listening: bool = True, healthy: bool = True, my_pid: int = 350677) -> bool:
    return is_superseded(
        "/unused", my_pid=my_pid, my_generation=1,
        read_table=lambda _d: {"active": active},
        is_listening=lambda _h, _p: listening,
        forward_is_live=lambda _a: healthy,
    )


def test_a_daemon_whose_route_a_live_forward_replaced_retires() -> None:
    assert _superseded(FORWARD)


def test_a_daemon_never_retires_to_a_forward_that_does_not_answer_health() -> None:
    """A tunnel listener whose far end is gone must not take the route."""
    assert not _superseded(FORWARD, healthy=False)
    from agent_bridge.self_retire import is_replaced_by_forward

    assert not is_replaced_by_forward(
        "/unused", read_table=lambda _d: {"active": FORWARD},
        is_listening=lambda _h, _p: True, forward_is_live=lambda _a: False,
    )


def test_a_daemon_stays_when_the_forward_is_not_explicit_live_or_pid_free() -> None:
    assert not _superseded(FORWARD, listening=False)
    assert not _superseded(LEGACY_FORWARD)  # never retire on an ambiguous entry
    assert not _superseded({**FORWARD, "pid": 42, "generation": 9}, listening=False)
    assert not _superseded(DAEMON)  # its own route

# -- the service verbs never act on the host bridge through the forward -------

def _forward_down(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., NoReturn]:
    _route(tmp_path, monkeypatch, FORWARD)
    monkeypatch.setattr(m, "_service_is_running", lambda: False)

    def boom(*_a: object, **_k: object) -> NoReturn:
        raise AssertionError("must not act over a forwarded route")

    return boom


def test_service_start_does_not_start_a_daemon_over_a_forward(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    boom = _forward_down(tmp_path, monkeypatch)
    for name in ("_reconcile_live_dynamic_daemon", "_systemd_available", "_spawn_detached_daemon"):
        monkeypatch.setattr(m, name, boom)
    m._service_start()
    assert "not starting a local daemon" in capsys.readouterr().out


def _stop_setup(monkeypatch: pytest.MonkeyPatch, killed: list[int], *, is_bridge: bool = True) -> None:
    monkeypatch.setattr(m, "_systemd_available", lambda: False)
    monkeypatch.setattr(m, "_win_task_exists", lambda: False)
    monkeypatch.setattr(m, "_read_pid_file", lambda: None)
    monkeypatch.setattr(m, "_pid_from_lock", lambda _port: None)
    monkeypatch.setattr(m, "_pid_on_port", lambda _port: 4242)
    monkeypatch.setattr(m, "_pid_is_agent_bridge", lambda pid, *_a: is_bridge)
    monkeypatch.setattr(m, "_kill_pid", killed.append)
    monkeypatch.setattr(m, "_service_is_running", lambda: False)


def test_service_stop_never_kills_the_forwards_listener(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _forward_down(tmp_path, monkeypatch)
    killed: list[int] = []
    _stop_setup(monkeypatch, killed)  # 4242 is the ssh session holding the forward
    m._service_stop()
    assert killed == []
    assert m._service_pid() is None  # nor is it reported as the bridge


def test_service_stop_treats_forwarded_route_as_local_service_down(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _route(tmp_path, monkeypatch, FORWARD)
    monkeypatch.setattr(m, "_systemd_available", lambda: True)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: None)
    monkeypatch.setattr(m, "_read_pid_file", lambda: None)
    monkeypatch.setattr(m, "_pid_from_lock", lambda port: 4242 if port == m._service_port() else None)
    monkeypatch.setattr(m, "_pid_on_port", lambda _port: 4242)
    monkeypatch.setattr(m, "_pid_is_agent_bridge", lambda _pid, *_a: False)
    monkeypatch.setattr(m, "_kill_pid", lambda _pid: (_ for _ in ()).throw(AssertionError("no kill")))
    monkeypatch.setattr(m, "_service_is_running", lambda: True)

    m._service_stop()

    output = capsys.readouterr()
    assert "[OK] agent-bridge stopped" in output.out
    assert "still responding" not in output.err


def test_service_stop_over_a_forward_still_stops_a_local_fixed_port_daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A local daemon on its configured port (no pid file) outlives a rejoin
    that rewrote the route to a forward; stop still finds it by its lock."""
    _forward_down(tmp_path, monkeypatch)
    killed: list[int] = []
    _stop_setup(monkeypatch, killed)  # 4242 on the forwarded port is the ssh session
    fixed = m._configured_port()
    assert fixed != m._service_port()
    alive = {7777}
    monkeypatch.setattr(m, "_pid_from_lock",
                        lambda port: 7777 if port == fixed and 7777 in alive else None)
    monkeypatch.setattr(m, "_pid_is_agent_bridge", lambda pid, *_a: pid in alive)
    def kill(pid: int) -> None:
        killed.append(pid)
        alive.discard(pid)

    monkeypatch.setattr(m, "_kill_pid", kill)
    m._service_stop()
    assert killed == [7777]


def test_service_stop_over_a_same_port_forward_still_stops_the_stray_daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The forward was published on the local daemon's own configured port;
    the stray daemon (no pid file) still holds that port's singleton lock."""
    _forward_down(tmp_path, monkeypatch)
    killed: list[int] = []
    _stop_setup(monkeypatch, killed)
    same = m._service_port()  # the forwarded port
    monkeypatch.setattr(m, "_configured_port", lambda: same)
    alive = {7777}
    monkeypatch.setattr(m, "_pid_from_lock",
                        lambda port: 7777 if port == same and 7777 in alive else None)
    monkeypatch.setattr(m, "_pid_is_agent_bridge", lambda pid, *_a: pid in alive)
    def kill(pid: int) -> None:
        killed.append(pid)
        alive.discard(pid)

    monkeypatch.setattr(m, "_kill_pid", kill)
    m._service_stop()
    assert killed == [7777]  # never 4242, the ssh session holding the forward


def test_service_stop_kills_a_port_listener_only_if_it_is_a_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _route(tmp_path, monkeypatch, {"bind": "127.0.0.1", "port": 39881, "generation": 1})
    killed: list[int] = []
    _stop_setup(monkeypatch, killed, is_bridge=False)
    m._service_stop()
    assert killed == []
    _stop_setup(monkeypatch, killed, is_bridge=True)
    m._service_stop()
    assert killed == [4242]


def test_deploy_never_cuts_over_the_host_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    boom = _forward_down(tmp_path, monkeypatch)
    import zdd.cutover

    monkeypatch.setattr(zdd.cutover, "CutoverOrchestrator", boom)
    from agent_bridge import venue_cli

    no_args: Any = None
    venue_cli._cmd_deploy(no_args)
    assert "no local daemon to deploy" in capsys.readouterr().out


def test_deploy_forward_skip_is_structured_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _route(tmp_path, monkeypatch, FORWARD)
    monkeypatch.setattr(m, "_service_is_running", lambda: False)
    monkeypatch.setattr(m, "_reap_abandoned_passive", lambda *_a, **_k: {})
    monkeypatch.setattr(m, "_json_out", lambda data: print(json.dumps(data)))

    from agent_bridge import venue_cli
    from agent_bridge import config as bridge_config

    monkeypatch.setattr(bridge_config, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(bridge_config, "load_or_create_auth_token", lambda: "tok")

    class _Cfg:
        bind = "127.0.0.1"

    monkeypatch.setattr(bridge_config, "load_config", lambda: _Cfg())

    import zdd.breadcrumb

    monkeypatch.setattr(zdd.breadcrumb, "read_breadcrumb", lambda _d: None)
    recovered: list[bool] = []

    def _recover(*_a: object, **_k: object) -> dict[str, object]:
        recovered.append(True)
        return {"recovered": False, "reason": "clean"}

    monkeypatch.setattr(zdd.breadcrumb, "recover_stale_cutover", _recover)

    def _args(*, json_out: bool, recover: bool) -> Any:
        return type(
            "Args",
            (),
            {
                "health_timeout": 1,
                "drain_timeout": 1,
                "force": False,
                "json": json_out,
                "recover": recover,
            },
        )()

    # The output flag never selects lifecycle work: both modes skip before
    # stale-cutover recovery and passive reaping.
    venue_cli._cmd_deploy(_args(json_out=True, recover=False))
    payload = json.loads(capsys.readouterr().out)
    assert payload["skipped"] is True
    assert payload["ok"] is False
    assert "no local daemon to deploy" in payload["error"]
    venue_cli._cmd_deploy(_args(json_out=False, recover=False))
    assert "no local daemon to deploy" in capsys.readouterr().out
    assert recovered == []
    # ``--recover`` is the one mode that continues: in both output modes.
    for json_out in (True, False):
        with pytest.raises(SystemExit) as exc:
            venue_cli._cmd_deploy(_args(json_out=json_out, recover=True))
        assert exc.value.code == 0
    assert recovered == [True, True]
    capsys.readouterr()


def test_deploy_rechecks_forward_inside_cutover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _route(tmp_path, monkeypatch, DAEMON)
    monkeypatch.setattr(m, "_service_is_running", lambda: False)
    monkeypatch.setattr(m, "_reap_abandoned_passive", lambda *_a, **_k: {})
    monkeypatch.setattr(m, "_json_out", lambda data: print(json.dumps(data)))

    from agent_bridge import venue_cli
    from agent_bridge import config as bridge_config

    monkeypatch.setattr(bridge_config, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(bridge_config, "load_or_create_auth_token", lambda: "tok")

    class _Cfg:
        bind = "127.0.0.1"
        db_path = tmp_path / "bridge.db"

    monkeypatch.setattr(bridge_config, "load_config", lambda: _Cfg())

    import zdd.breadcrumb
    import zdd.cutover

    monkeypatch.setattr(zdd.breadcrumb, "read_breadcrumb", lambda _d: None)
    monkeypatch.setattr(
        zdd.breadcrumb,
        "recover_stale_cutover",
        lambda *_a, **_k: {"recovered": False, "reason": "clean"},
    )

    class FakeCutoverOrchestrator:
        def __init__(
            self, *_a: object, refuse_old: Callable[[Any], str | None] | None = None, **_k: object,
        ) -> None:
            self._refuse_old = refuse_old

        def run(self, **_k: object) -> Any:
            (tmp_path / "active.json").write_text(
                json.dumps({"active": FORWARD}), encoding="utf-8"
            )
            reason = self._refuse_old(FORWARD) if self._refuse_old else None
            assert reason

            class Result:
                ok = False
                error = reason
                steps = [f"refused: {reason}"]

                def to_dict(self) -> dict[str, object]:
                    return {"ok": self.ok, "error": self.error, "steps": self.steps}

            return Result()

    monkeypatch.setattr(zdd.cutover, "CutoverOrchestrator", FakeCutoverOrchestrator)
    args = type(
        "Args",
        (),
        {
            "health_timeout": 1,
            "drain_timeout": 1,
            "force": False,
            "json": False,
            "recover": False,
        },
    )()
    with pytest.raises(SystemExit) as exc:
        venue_cli._cmd_deploy(args)
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "refused:" in out
    assert "no local daemon to deploy" in out


class _ReachedLocalStart(Exception):
    pass


def _direct_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    forward_answers: bool,
    age_s: float,
    active: dict[str, Any] = FORWARD,
    daemon_running: bool = False,
) -> None:
    """Run ``_cmd_start`` over a forward record; stop at local app creation."""
    _route(tmp_path, monkeypatch, active)
    old = (tmp_path / "active.json").stat().st_mtime - age_s
    os.utime(tmp_path / "active.json", (old, old))

    import time as _time

    from agent_bridge import config as bridge_config
    from agent_bridge import app as bridge_app
    from agent_bridge import routing_state, service_start_cli, singleton
    from agent_bridge import winjob

    cfg = SimpleNamespace(
        port=0,
        bind="127.0.0.1",
        enable_credential_relay=True,
        idle_shutdown_seconds=0,
    )
    monkeypatch.setattr(_time, "sleep", lambda *_a: None)
    monkeypatch.setattr(
        routing_state, "probe_forwarded_route",
        lambda _active, **_k: None if forward_answers else "did not answer /health",
    )
    monkeypatch.setattr(bridge_config, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(bridge_config, "load_config", lambda: cfg)
    monkeypatch.setattr(bridge_config, "migrate_config", lambda loaded: loaded)
    monkeypatch.setattr(bridge_config, "write_default_config", lambda _cfg: None)
    monkeypatch.setattr(bridge_config, "load_or_create_auth_token", lambda: "tok")
    monkeypatch.setattr(winjob, "setup_kill_on_close_job", lambda: None)

    class _Singleton:
        def __init__(self, *_a: object, **_k: object) -> None:
            pass

        def acquire(self) -> None:
            if daemon_running:
                raise singleton.AlreadyRunningError(tmp_path / "agent-bridge.lock", None)

        def release(self) -> None:
            pass

    def _reached(*_a: object, **_k: object) -> NoReturn:
        raise _ReachedLocalStart

    monkeypatch.setattr(singleton, "SingleInstance", _Singleton)
    monkeypatch.setattr(bridge_app, "create_app", _reached)
    args: Any = SimpleNamespace(port=None, bind=None, idle_shutdown=None, passive=False)
    service_start_cli._cmd_start(args)


def test_direct_start_skips_instead_of_publishing_over_a_live_forward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _direct_start(tmp_path, monkeypatch, forward_answers=True, age_s=3600)
    assert "not publishing or starting a local daemon" in capsys.readouterr().out
    assert (tmp_path / "active.json").exists()


@pytest.mark.parametrize("active", [FORWARD, LEGACY_FORWARD])
def test_direct_start_reclaims_a_stale_forward_instead_of_skipping_forever(
    active: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A dead forward record must not make every supervised start a clean no-op."""
    with pytest.raises(_ReachedLocalStart):
        _direct_start(tmp_path, monkeypatch, forward_answers=False, age_s=3600, active=active)
    captured = capsys.readouterr()
    assert "RECLAIM" in captured.err
    assert "SKIP" not in captured.out
    assert not (tmp_path / "active.json").exists()
    kept = json.loads((tmp_path / "active.json.stale-forward").read_text(encoding="utf-8"))
    assert kept["active"] == active


def test_direct_start_exits_non_zero_while_a_fresh_forward_is_not_answering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """A just-written forward may still be coming up: let the supervisor retry."""
    with pytest.raises(SystemExit) as info:
        _direct_start(tmp_path, monkeypatch, forward_answers=False, age_s=0)
    assert info.value.code == 1
    assert "WAIT" in capsys.readouterr().err
    assert (tmp_path / "active.json").exists()


def test_direct_start_keeps_a_stale_forward_when_a_daemon_already_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Never unpublish the route and report success while another daemon holds the slot."""
    with pytest.raises(SystemExit) as info:
        _direct_start(
            tmp_path, monkeypatch, forward_answers=False, age_s=3600, daemon_running=True,
        )
    assert info.value.code == 1
    assert "already running" in capsys.readouterr().err
    assert (tmp_path / "active.json").exists()
    assert not (tmp_path / "active.json.stale-forward").exists()


def test_direct_start_keeps_a_stale_forward_while_another_port_holds_a_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The port-scoped singleton must not let a dynamic start bypass an explicit-port incumbent."""
    from single_instance_lease import SingleInstance

    incumbent = SingleInstance(tmp_path, service="agent-bridge", port=39001)
    incumbent.acquire()
    try:
        with pytest.raises(SystemExit) as info:
            _direct_start(tmp_path, monkeypatch, forward_answers=False, age_s=3600)
    finally:
        incumbent.release()
    assert info.value.code == 1
    assert "agent-bridge.39001.lock" in capsys.readouterr().err
    assert (tmp_path / "active.json").exists()
    assert not (tmp_path / "active.json.stale-forward").exists()


def test_lease_probe_never_rewrites_an_available_lease(tmp_path: Path) -> None:
    """Probing other ports' leases must leave their recorded owner pid untouched."""
    from single_instance_lease import SingleInstance

    from agent_bridge.service_start_cli import _lease_is_held

    lock = tmp_path / "agent-bridge.0.lock"
    lock.write_text("12345               ", encoding="ascii")
    assert not _lease_is_held(lock)
    assert lock.read_text(encoding="ascii") == "12345               "
    held = SingleInstance(tmp_path, service="agent-bridge", port=39002)
    held.acquire()
    try:
        assert _lease_is_held(tmp_path / "agent-bridge.39002.lock")
    finally:
        held.release()


def test_set_aside_only_moves_the_forward_it_assessed(tmp_path: Path) -> None:
    from agent_bridge.routing_state import set_aside_stale_forward

    path = tmp_path / "active.json"
    path.write_text(json.dumps({"active": FORWARD}), encoding="utf-8")
    old = path.stat().st_mtime - 3600
    os.utime(path, (old, old))
    assert not set_aside_stale_forward(tmp_path, {**FORWARD, "port": 1})  # rewritten since
    assert (tmp_path / "active.json").exists()
    assert set_aside_stale_forward(tmp_path, FORWARD)
    assert not (tmp_path / "active.json").exists()
    assert (tmp_path / "active.json.stale-forward").exists()
    assert not set_aside_stale_forward(tmp_path, FORWARD)  # nothing left to move


def test_set_aside_keeps_a_forward_renewed_with_identical_contents(tmp_path: Path) -> None:
    """A launcher republishing the same row after assessment must not be reclaimed."""
    from agent_bridge.routing_state import set_aside_stale_forward

    (tmp_path / "active.json").write_text(json.dumps({"active": FORWARD}), encoding="utf-8")
    assert not set_aside_stale_forward(tmp_path, FORWARD)
    assert (tmp_path / "active.json").exists()


def test_set_aside_never_moves_a_native_daemon_route(tmp_path: Path) -> None:
    """A forward replaced by a native daemon row is not reclaimed, even if it matches."""
    from agent_bridge import routing_state
    from zdd import routing

    routing_state.publish_daemon_route_unless_forwarded(
        tmp_path, bind="127.0.0.1", port=39881, pid=os.getpid(), version="0.4.4",
    )
    table = routing.read_table(tmp_path)
    assert isinstance(table, dict)
    native = table["active"]
    assert isinstance(native, dict) and not routing_state.active_route_is_forward(native)
    path = tmp_path / "active.json"
    old = path.stat().st_mtime - 3600
    os.utime(path, (old, old))
    assert not routing_state.set_aside_stale_forward(tmp_path, native)
    assert path.exists()
    assert not (tmp_path / "active.json.stale-forward").exists()


def test_route_publication_always_refuses_a_forward(tmp_path: Path) -> None:
    """Publication never demotes a forward: a stale one is set aside first."""
    from agent_bridge import routing_state
    from zdd import routing

    (tmp_path / "active.json").write_text(json.dumps({"active": FORWARD}), encoding="utf-8")
    with pytest.raises(routing_state.ForwardedRouteRefused):
        routing_state.publish_daemon_route_unless_forwarded(
            tmp_path, bind="127.0.0.1", port=39881, pid=os.getpid(), version="0.4.4",
        )
    table = routing.read_table(tmp_path)
    assert table is not None and table["active"] == FORWARD


def _serve_once(status: int, body: bytes) -> tuple[int, Callable[[], None]]:
    import socket
    import threading

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port: int = server.getsockname()[1]

    def answer() -> None:
        conn, _ = server.accept()
        with conn:
            conn.recv(4096)
            if status:
                conn.sendall(
                    b"HTTP/1.1 %d X\r\nContent-Type: application/json\r\n"
                    b"Content-Length: %d\r\nConnection: close\r\n\r\n%s"
                    % (status, len(body), body)
                )

    thread = threading.Thread(target=answer, daemon=True)
    thread.start()

    def close() -> None:
        thread.join(5)
        server.close()

    return port, close


@pytest.mark.parametrize(
    ("status", "body", "healthy"),
    [
        (0, b"", False),  # a tunnel listener that accepts and drops
        (200, b'{"service":"other","status":"ok","ready":true}', False),
        (200, b'{"service":"agent-bridge","status":"ok","ready":false}', False),
        (200, b"not json", False),
        (503, b"{}", False),
        (200, b'{"service":"agent-bridge","status":"ok","ready":true}', True),
    ],
)
def test_forward_probe_requires_a_ready_agent_bridge_health_answer(
    status: int, body: bytes, healthy: bool,
) -> None:
    from agent_bridge.routing_state import probe_forwarded_route

    port, close = _serve_once(status, body)
    try:
        reason = probe_forwarded_route({"bind": "127.0.0.1", "port": port}, timeout=2.0)
    finally:
        close()
    assert (reason is None) is healthy, reason


def test_forward_probe_deadline_bounds_a_trickling_response() -> None:
    """Bytes arriving just inside each socket timeout must not extend the probe."""
    import socket
    import threading
    import time

    from agent_bridge.routing_state import probe_forwarded_route

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port: int = server.getsockname()[1]
    stop = threading.Event()

    def trickle() -> None:
        conn, _ = server.accept()
        with conn:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 OK\r\n")
            while not stop.wait(0.1):
                try:
                    conn.sendall(b"X")
                except OSError:
                    return

    thread = threading.Thread(target=trickle, daemon=True)
    thread.start()
    started = time.monotonic()
    try:
        reason = probe_forwarded_route({"bind": "127.0.0.1", "port": port}, timeout=0.5)
    finally:
        stop.set()
        thread.join(5)
        server.close()
    assert reason is not None
    assert time.monotonic() - started < 3.0


_INSTALL_SH = Path(__file__).resolve().parents[1] / "scripts" / "install.sh"


def _install_sh_active_is_forward(active: dict[str, Any], tmp_path: Path) -> bool:
    install_dir = tmp_path / "agent-bridge"
    install_dir.mkdir()
    (install_dir / "active.json").write_text(json.dumps({"active": active}))
    text = _INSTALL_SH.read_text(encoding="utf-8")
    fn = text.split("_active_is_forward() {", 1)[1].split("\n}\n\n_active_host", 1)[0]
    script = (
        f"INSTALL_DIR={install_dir!s}; VENV_DIR={tmp_path!s}/missing\n"
        f"_bootstrap_python() {{ printf '%s' '{sys.executable}'; }}\n"
        "_active_is_forward() {"
        + fn
        + "\n}\n_active_is_forward\n"
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    return result.returncode == 0


@pytest.mark.skipif(os.name == "nt", reason="a POSIX bash environment is needed")
@pytest.mark.parametrize(
    ("active", "expected"),
    [
        (FORWARD, True),
        (LEGACY_FORWARD, True),
        (BOUND_PIDLESS, False),
    ],
)
def test_install_sh_forward_classifier(active: dict[str, Any], expected: bool, tmp_path: Path) -> None:
    assert _install_sh_active_is_forward(active, tmp_path) is expected


@pytest.mark.skipif(os.name == "nt", reason="a POSIX bash environment is needed")
@pytest.mark.parametrize(
    ("active", "prepared", "expected"),
    [
        (FORWARD, True, True),
        (BOUND_PIDLESS, True, False),
        (BOUND_PIDLESS, False, True),  # nothing can read the table: fail closed
    ],
)
def test_install_sh_forward_guard_uses_prepared_bootstrap(active: dict[str, Any], prepared: bool, expected: bool, tmp_path: Path) -> None:
    """The guard reads through prepared Python, or fails closed without it."""
    install_dir = tmp_path / "agent-bridge"
    install_dir.mkdir()
    (install_dir / "active.json").write_text(json.dumps({"active": active}))
    text = _INSTALL_SH.read_text(encoding="utf-8")
    fn = text.split("_active_is_forward() {", 1)[1].split("\n}\n\n_active_host", 1)[0]
    bootstrap = f"printf '%s' '{sys.executable}'" if prepared else "return 1"
    script = (
        f"INSTALL_DIR={install_dir!s}; VENV_DIR={tmp_path!s}/missing; PATH=/nonexistent\n"
        "_rt_python() { echo INCUMBENT >&2; return 99; }\n"
        f"_bootstrap_python() {{ {bootstrap}; }}\n"
        "_active_is_forward() {" + fn + "\n}\n_active_is_forward\n"
    )
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run([bash, "-c", script], capture_output=True, text=True)
    assert (result.returncode == 0) is expected


def test_install_sh_update_checks_forward_before_lifecycle_actions() -> None:
    text = _INSTALL_SH.read_text(encoding="utf-8")
    helper = text.split("_update_lifecycle_drain_stop() {", 1)[1].split("\n}\n\n_update_lifecycle_start", 1)[0]
    body = text.split("do_update() {", 1)[1].split("\n}\n\ncase", 1)[0]
    forward_at = body.index("active_forward=false")
    revalidate_at = body.index('_update_lifecycle_drain_stop "$predecessor_signature"')
    start_at = body.index('_update_lifecycle_start "$predecessor_signature"')
    assert forward_at < revalidate_at < start_at
    assert helper.index("_update_lifecycle_still_targets_predecessor") < helper.index("_drain_service") \
        < helper.rindex("_update_lifecycle_still_targets_predecessor") < helper.index("do_stop")
    assert 'if [[ "$active_forward" == true ]]; then' in body
    assert 'Forwarded host bridge route still active -- not starting a local daemon' in body
    assert 'Forwarded host bridge route appeared during update -- skipping drain/stop/start' in text
    assert 'Active route changed during update -- skipping drain/stop/start' in text
    assert '&& "$active_forward" != true' in body
    assert '_update_lifecycle_drain_stop "$predecessor_signature" "${AGENT_BRIDGE_DRAIN_TIMEOUT:-120}"' in body
    assert "falling back to drain/stop/start" not in body
    assert '_update_lifecycle_start "$predecessor_signature" "Starting service..."' in body
    assert '_update_lifecycle_start "$predecessor_signature" "Restarting the previous version..."' in body
    assert '_update_lifecycle_start "$predecessor_signature" "Restarting the previous service..."' in body


@pytest.mark.skipif(os.name == "nt", reason="a POSIX bash environment is needed")
def test_install_sh_start_does_not_start_a_daemon_over_a_forward(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".agent-bridge").mkdir(parents=True)
    (home / ".agent-bridge" / "active.json").write_text(json.dumps({"active": FORWARD}))
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "curl").write_text("#!/bin/sh\nexit 7\n")  # the forward is down
    (fake_bin / "curl").chmod(0o755)
    env = {**os.environ, "HOME": str(home), "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run(["bash", str(_INSTALL_SH), "start"], capture_output=True,
                            text=True, env=env, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    assert "not starting a local daemon" in result.stdout
    assert not (home / ".agent-bridge" / "agent-bridge.pid").exists()


@pytest.mark.skipif(os.name == "nt", reason="a POSIX bash environment is needed")
@pytest.mark.parametrize(
    ("current", "starts", "stops"),
    [("", True, False), ("sig", True, True), ("other", False, False)],
)
def test_install_sh_update_start_accepts_the_route_its_own_stop_cleared(current: str, starts: bool, stops: bool) -> None:
    text = _INSTALL_SH.read_text(encoding="utf-8")
    helpers = text.split("_update_lifecycle_still_targets_predecessor() {", 1)[1].split(
        "\n}\n\n_active_host", 1)[0]
    script = (
        "_active_is_forward() { return 1; }\n"
        f"_active_signature() {{ printf '%s' '{current}'; }}\n"
        "_step() { :; }\n_drain_service() { :; }\n"
        "do_start() { echo STARTED; }\ndo_stop() { echo STOPPED; }\n"
        "_update_lifecycle_still_targets_predecessor() {" + helpers + "\n}\n"
        "_update_lifecycle_start sig || true\n_update_lifecycle_drain_stop sig || true\n"
    )
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout
    assert ("STARTED" in out) is starts
    assert ("STOPPED" in out) is stops


@pytest.mark.skipif(os.name == "nt", reason="a POSIX bash environment is needed")
@pytest.mark.parametrize(
    ("after", "forward", "stops"),
    [
        ("sig", False, True),     # still the pinned predecessor after the drain
        ("", False, True),        # the drained predecessor exited and cleared its route
        ("other", False, False),  # another daemon took the route during the drain
        ("sig", True, False),     # a venue forward published during the drain
    ],
)
def test_install_sh_update_drain_stop_revalidates_the_route_after_draining(after: str, forward: bool, stops: bool, tmp_path: Path) -> None:
    """The drain can block for its full timeout; a forward published meanwhile
    must not be stopped by the update's last-resort port cleanup."""
    text = _INSTALL_SH.read_text(encoding="utf-8")
    helpers = text.split("_update_lifecycle_still_targets_predecessor() {", 1)[1].split(
        "\n}\n\n_active_host", 1)[0]
    marker = tmp_path / "drained"
    script = (
        f"_drained() {{ [[ -e '{marker.as_posix()}' ]]; }}\n"
        f"_active_is_forward() {{ _drained && {'true' if forward else 'false'}; }}\n"
        f"_active_signature() {{ if _drained; then printf '%s' '{after}'; else printf sig; fi; }}\n"
        "_step() { :; }\n_warn() { :; }\n"
        f"_drain_service() {{ touch '{marker.as_posix()}'; echo DRAINED; }}\n"
        "do_stop() { echo STOPPED; }\ndo_start() { :; }\n"
        "_update_lifecycle_still_targets_predecessor() {" + helpers + "\n}\n"
        "_pinned_base_url() { echo http://127.0.0.1:9280; }\n"
        "_update_lifecycle_drain_stop sig && echo RESULT=0 || echo RESULT=1\n"
    )
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout
    assert "DRAINED" in out
    assert ("STOPPED" in out) is stops
    assert ("RESULT=0" in out) is stops


@pytest.mark.skipif(os.name == "nt", reason="a POSIX bash environment is needed")
@pytest.mark.parametrize(("after", "acts"), [("", True), ('{"port":41000}', False)])
def test_install_sh_an_empty_pin_expects_the_route_to_stay_empty(after: str, acts: bool, tmp_path: Path) -> None:
    """An empty pin is the legacy fixed-port predecessor with no route; a daemon
    that publishes one during the drain is a successor and is never stopped (and
    allow-absent never lets a start run over it)."""
    text = _INSTALL_SH.read_text(encoding="utf-8")
    helpers = text.split("_update_lifecycle_still_targets_predecessor() {", 1)[1].split(
        "\n}\n\n_active_host", 1)[0]
    marker = tmp_path / "drained"
    script = (
        f"_drained() {{ [[ -e '{marker.as_posix()}' ]]; }}\n"
        "_active_is_forward() { return 1; }\n"
        f"_active_signature() {{ if _drained; then printf '%s' '{after}'; fi; }}\n"
        "_step() { :; }\n_warn() { :; }\nPORT=9280\n"
        f"_drain_service() {{ touch '{marker.as_posix()}'; }}\n"
        "do_stop() { echo STOPPED; }\ndo_start() { echo STARTED; }\n"
        "_update_lifecycle_still_targets_predecessor() {" + helpers + "\n}\n"
        "_update_lifecycle_drain_stop '' || true\n_update_lifecycle_start '' || true\n"
    )
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout
    assert ("STOPPED" in out) is acts
    assert ("STARTED" in out) is acts


@pytest.mark.skipif(os.name == "nt", reason="a POSIX bash environment is needed")
@pytest.mark.parametrize(
    ("signature", "url"),
    [
        ('{"bind":"127.0.0.1","generation":7,"pid":123,"port":41000}', "http://127.0.0.1:41000"),
        ('{"bind":"0.0.0.0","generation":null,"pid":null,"port":41000}', "http://127.0.0.1:41000"),
        ('{"bind":"::","generation":null,"pid":null,"port":41000}', "http://[::1]:41000"),
        ("", "http://127.0.0.1:9280"),  # no route: the fixed-port daemon
    ],
)
def test_install_sh_update_drain_is_pinned_to_the_validated_predecessor(signature: str, url: str) -> None:
    """A route rewritten (e.g. to a forward) after validation can't redirect the
    drain: it targets the predecessor's own endpoint via AGENT_BRIDGE_BASE_URL."""
    text = _INSTALL_SH.read_text(encoding="utf-8")
    helpers = text.split("_pinned_base_url() {", 1)[1].split("\n}\n\n_update_lifecycle_start", 1)[0]
    script = (
        "PORT=9280\n"
        "_update_lifecycle_still_targets_predecessor() { return 0; }\n"
        '_drain_service() { echo "DRAIN=${AGENT_BRIDGE_BASE_URL:-}"; }\n'
        "do_stop() { :; }\n_warn() { echo \"WARN $*\"; }\n"
        f"_route_python() {{ printf '%s' '{sys.executable}'; }}\n"
        "_pinned_base_url() {" + helpers + "\n}\n"
        f"_update_lifecycle_drain_stop '{signature}'\n"
        'echo "AFTER=${AGENT_BRIDGE_BASE_URL:-unset}"\n'
    )
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout
    assert f"DRAIN={url}" in out
    assert "AFTER=unset" in out  # pinned only for the drain itself
