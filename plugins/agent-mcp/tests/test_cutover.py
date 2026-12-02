"""Tests for zero-downtime `serve` cutover (agent_mcp.cutover, and the
Server-side control-plane additions in agent_mcp.serve).

Covers the unit-level pieces directly (control op dispatch, lease bypass for
--passive, the token-path pid-keying that fixes the cross-attempt token
collision, flip_data_handle's POSIX symlink swap) plus one full subprocess
end-to-end test that spawns a real "old" daemon, runs a real cutover against
it, and confirms: the old process actually exits, the fixed client-facing
handle now resolves to the new generation, and a plain data-plane client
(unaware anything happened) transparently reaches it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import time

import pytest
from zdd import routing

from agent_mcp import cutover as _cutover
from agent_mcp.serve import (
    _HAS_AF_UNIX,
    Server,
    _control_token_path,
    flip_data_handle,
)


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def test_spawn_passive_daemon_launches_through_spawn_daemon(
    tmp_path, monkeypatch,
):
    """Regression test: spawn_passive_daemon() must launch through the shared
    resident-daemon primitive ``agent_procutil.spawn_daemon`` -- which breaks
    the child away from a kill-on-close Job around this short-lived cutover
    process -- with an explicit cwd at the stable data root (never the
    caller's cwd) and the generation's own log file (never DEVNULL), plus
    windowless_python() so a Windows venv python.exe re-exec cannot flash a
    fresh console. The control token travels only as an env override."""
    import agent_procutil

    captured: dict = {}

    class _FakeProc:
        pid = 99999

    def _fake_spawn_daemon(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return _FakeProc()

    monkeypatch.setattr(agent_procutil, "spawn_daemon", _fake_spawn_daemon)
    monkeypatch.setattr(
        subprocess, "Popen",
        lambda *_a, **_k: pytest.fail("must not hand-roll a Popen for the daemon"))
    expected_python = agent_procutil.windowless_python(sys.executable)

    ctx = _cutover._CutoverContext(
        data_root=tmp_path, new_socket_path=tmp_path / "g2.sock",
        new_log_path=tmp_path / "g2.log", new_control_token="tok",
        old_control_token=None, token_by_port={},
    )
    proc = _cutover.spawn_passive_daemon(ctx, 12345)

    assert proc.pid == 99999
    assert captured["argv"][0] == expected_python
    assert captured["argv"][1:4] == ["-m", "agent_mcp", "serve"]
    assert "--passive" in captured["argv"]
    kwargs = captured["kwargs"]
    assert kwargs["cwd"] == tmp_path.resolve()
    assert kwargs["log_path"] == (tmp_path / "g2.log").resolve()
    assert kwargs["env_overrides"]["AGENT_MCP_CONTROL_TOKEN"] == "tok"
    # A refused breakaway must fail this pre-commit spawn (rolled back), never
    # promote a generation that dies when the launching updater's Job closes.
    assert not kwargs.get("contained_fallback")
    assert ctx.token_by_port[12345] == "tok"


def test_spawn_passive_daemon_resolves_relative_home_before_the_spawn(
    tmp_path, monkeypatch,
):
    """With a relative AGENT_MCP_HOME the generation paths are relative to the
    cutover caller; the daemon runs from the resolved home, so it must receive
    them (and AGENT_MCP_HOME itself) already absolute, never ``home/home/...``."""
    from pathlib import Path

    import agent_procutil

    captured: dict = {}

    class _FakeProc:
        pid = 4242

    def _fake_spawn_daemon(argv, **kwargs):
        captured.update(argv=argv, kwargs=kwargs)
        return _FakeProc()

    monkeypatch.setattr(agent_procutil, "spawn_daemon", _fake_spawn_daemon)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_MCP_HOME", "home")
    rel = Path("home")
    ctx = _cutover._CutoverContext(
        data_root=rel, new_socket_path=rel / "serve-g2.sock",
        new_log_path=rel / "serve-g2.log", new_control_token="tok",
        old_control_token=None, token_by_port={},
    )
    _cutover.spawn_passive_daemon(ctx, 12345)

    home = (tmp_path / "home").resolve()
    argv, kwargs = captured["argv"], captured["kwargs"]
    assert argv[argv.index("--socket") + 1] == str(home / "serve-g2.sock")
    assert kwargs["cwd"] == home
    assert kwargs["log_path"] == home / "serve-g2.log"
    assert kwargs["env_overrides"]["AGENT_MCP_HOME"] == str(home)
    assert kwargs["env_overrides"]["AGENT_MCP_CONTROL_TOKEN"] == "tok"


def test_spawn_passive_daemon_real_spawn_logs_and_runs_from_data_root(
    tmp_path, monkeypatch,
):
    """End to end through the real primitive: the generation log gets the
    launch header and the child runs from the data root."""
    import agent_procutil

    seen: dict = {}
    real = agent_procutil.spawn_daemon

    def _record(argv, **kwargs):
        seen.update(kwargs)
        return real([sys.executable, "-c", "import os; print(os.getcwd())"], **kwargs)

    monkeypatch.setattr(agent_procutil, "spawn_daemon", _record)
    home = tmp_path / "home"
    home.mkdir()
    ctx = _cutover._CutoverContext(
        data_root=home, new_socket_path=home / "g3.sock",
        new_log_path=home / "g3.log", new_control_token="ctl-sentinel-5e9b",
        old_control_token=None, token_by_port={},
    )
    proc = _cutover.spawn_passive_daemon(ctx, 23456)
    assert proc.wait(timeout=60) == 0, (home / "g3.log").read_text(encoding="utf-8")
    lines = (home / "g3.log").read_text(encoding="utf-8").splitlines()
    assert "spawn_daemon cwd=" in lines[0]
    assert "display=agent_mcp serve --passive --control-port 23456" in lines[0]
    assert "ctl-sentinel-5e9b" not in lines[0], "the control token never reaches the log header"
    assert os.path.samefile(lines[-1].strip(), home)


# ── control op dispatch (unit-level, no sockets) ─────────────────────────


def test_control_dispatch_rejects_wrong_token():
    server = Server("unused.sock", enable_lease=False, control_token="right")
    resp = server._control_dispatch({"op": "ping", "token": "wrong"})
    assert resp == {"ok": False, "error": "unauthorized"}


def test_control_dispatch_ping_reports_state():
    server = Server("unused.sock", enable_lease=False, control_token="t")
    resp = server._control_dispatch({"op": "ping", "token": "t"})
    assert resp["ok"] and resp["pong"] is True
    assert resp["draining"] is False
    assert resp["attached"] == 0


def test_control_dispatch_drain_reports_busy_sessions_key():
    """zdd.cutover reads exactly `busy_sessions` from the drain reply (and
    `drained`/`clean`/`forced` from the *client's* drain() return, a
    different shape) -- a renamed/missing key here silently breaks the real
    orchestrator's busy-oracle wait without any test ever calling it."""
    server = Server("unused.sock", enable_lease=False, control_token="t")
    resp = server._control_dispatch({"op": "drain", "token": "t"})
    assert resp["ok"] is True
    assert resp["busy_sessions"] == 0
    assert server.draining is True


def test_control_dispatch_drain_reflects_attached_count():
    server = Server("unused.sock", enable_lease=False, control_token="t")
    server._attached = 2
    resp = server._control_dispatch({"op": "drain", "token": "t"})
    assert resp["busy_sessions"] == 2


def test_control_dispatch_undrain_clears_draining():
    server = Server("unused.sock", enable_lease=False, control_token="t")
    server._control_dispatch({"op": "drain", "token": "t"})
    assert server.draining is True
    resp = server._control_dispatch({"op": "undrain", "token": "t"})
    assert resp == {"ok": True}
    assert server.draining is False


def test_control_dispatch_unknown_op():
    server = Server("unused.sock", enable_lease=False, control_token="t")
    resp = server._control_dispatch({"op": "bogus", "token": "t"})
    assert resp["ok"] is False
    assert "unknown control op" in resp["error"]


# ── passive lease bypass ──────────────────────────────────────────────────


def test_passive_server_skips_lease_acquisition():
    """A --passive instance must never contend for the home-wide single-
    instance lease -- it binds its own distinct socket_path, and what makes
    it the daemon real clients reach is the routing flip, not the lease."""
    server = Server("some/other/path.sock", enable_lease=True, passive=True)
    assert server._acquire_lease() is True
    assert server._lease is None  # never even constructed a SingleInstance


@pytest.mark.asyncio
async def test_passive_server_never_self_publishes_to_routing_table(tmp_path):
    """Regression test: a --passive daemon must NOT publish itself as the
    zdd-routing-table's active control endpoint. The orchestrator's own
    CutoverOrchestrator.run() already does that at the flip step, using the
    exact port it chose -- a passive daemon publishing itself first would
    race ahead of health-gating (a crash between self-publish and a failed
    health check leaves the table pointing at a dead daemon) and corrupt the
    demote-to-`previous` bookkeeping (the orchestrator would see the
    passive's own premature entry as "old" and demote that, not the real
    predecessor)."""
    from zdd import routing

    server = Server(str(tmp_path / "serve-g9.sock"), enable_lease=False,
                    passive=True, control_port=0)
    await server._start_control_listener()
    try:
        assert routing.read_active_endpoint(tmp_path, verify_listener=False) is None
    finally:
        await server._stop_control_listener()


@pytest.mark.asyncio
async def test_non_passive_server_self_publishes_to_routing_table(tmp_path):
    """The positive case: a plain (non-passive) daemon DOES self-publish, so
    the very first cutover ever run has something to discover (agent-mcp has
    no static/well-known control port to fall back on)."""
    from zdd import routing

    server = Server(str(tmp_path / "serve.sock"), enable_lease=False,
                    control_port=0, version="9.9.9")
    await server._start_control_listener()
    try:
        active = routing.read_active_endpoint(tmp_path, verify_listener=False)
        assert active is not None
        assert active.version == "9.9.9"
    finally:
        await server._stop_control_listener()


@pytest.mark.asyncio
async def test_promoted_passive_daemon_acquires_lease_once_old_retires(tmp_path):
    """Regression test: a --passive daemon skips the single-instance lease
    entirely at startup (so it never contends with the still-live old
    generation while being health-gated). But once promoted (the cutover
    commits and the old generation retires), it must NOT keep running with
    NO lease held forever -- that silently weakens the one-host-per-home
    invariant forward._ensure_serve() depends on (a transient connect
    failure + discard_stale_handle() could let a THIRD serve spawn and bind
    the fixed handle while this one is still serving, splitting attached
    sessions across two daemons). _late_lease_loop() must retry acquiring
    the SAME (un-suffixed) lease in the background and succeed once the old
    generation's lease is actually released."""
    old = Server(str(tmp_path / "serve.sock"), enable_lease=True)
    assert old._acquire_lease() is True  # simulates the still-live old daemon

    promoted = Server(str(tmp_path / "serve-g2.sock"), enable_lease=True,
                      passive=True)
    assert promoted._acquire_lease() is True  # passive: skips the lease
    assert promoted._lease is None

    loop_task = asyncio.create_task(promoted._late_lease_loop())
    try:
        # Old generation still holds the lease -- the retry must not succeed.
        await asyncio.sleep(0.2)
        assert promoted._lease is None

        # Old generation retires (the real trigger: CutoverClient.shutdown()
        # calling old daemon's own _release_lease() via process exit).
        old._release_lease()

        # The promoted generation must now acquire it within a few retries.
        for _ in range(50):
            if promoted._lease is not None:
                break
            await asyncio.sleep(0.05)
        assert promoted._lease is not None
    finally:
        loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop_task
        promoted._release_lease()


@pytest.mark.asyncio
async def test_late_lease_loop_is_noop_when_not_passive_or_lease_disabled(tmp_path):
    """The loop must do nothing for a plain daemon (it already acquired the
    lease normally in _acquire_lease) or when leasing is disabled entirely."""
    plain = Server(str(tmp_path / "serve.sock"), enable_lease=True)
    await plain._late_lease_loop()  # returns immediately; not --passive
    assert plain._lease is None

    disabled = Server(str(tmp_path / "serve2.sock"), enable_lease=False,
                      passive=True)
    await disabled._late_lease_loop()  # returns immediately; lease disabled
    assert disabled._lease is None


@pytest.mark.asyncio
async def test_control_token_written_atomically_no_tmp_leftover(tmp_path):
    """Regression test: the control-token sidecar must be written via a temp
    file + os.replace(), never a direct Path.write_text(). A crash mid-write
    with the non-atomic form could leave a truncated/empty token file on
    disk -- and an empty token is explicitly treated as "missing" elsewhere
    in this module, which would make a live, control-capable daemon look
    "pre-feature" to a subsequent `agent-mcp cutover`. This asserts the
    happy path leaves a full, valid token and no stray .tmp* file behind."""
    server = Server(str(tmp_path / "serve.sock"), enable_lease=False,
                    control_port=0)
    await server._start_control_listener()
    try:
        token_path = _control_token_path(tmp_path, os.getpid())
        assert token_path.read_text(encoding="utf-8") == server._control_token
        assert not list(tmp_path.glob("*.tmp*"))
    finally:
        await server._stop_control_listener()


# ── cleanup must never destroy a handle a flip already repointed ─────────



@pytest.mark.skipif(not _HAS_AF_UNIX, reason="POSIX symlink ownership check")
def test_cleanup_endpoint_leaves_a_flipped_symlink_alone(tmp_path):
    """Regression test (caught by CI on the first PR revision, not by any
    local run -- a timing-dependent race): the old daemon's own socket_path
    IS the fixed, client-facing handle when it was never started with
    --socket. If a cutover flips that exact path into a symlink pointing at
    the newly-promoted generation *before* this (correctly retiring) old
    daemon's cleanup runs, an unconditional unlink would destroy the new
    generation's handle moments after the cutover committed. A symlink here
    is never this daemon's own artifact (it only ever binds a plain file/
    real socket), so cleanup must detect one and leave it alone."""
    fixed = tmp_path / "serve.sock"
    other_gen = tmp_path / "serve-g2.sock"
    other_gen.touch()
    flip_data_handle(other_gen, legacy_path=fixed)
    assert fixed.is_symlink()

    server = Server(str(fixed), enable_lease=False)
    server._cleanup_endpoint()

    assert fixed.is_symlink(), "cleanup must not remove a handle it doesn't own"
    assert os.readlink(fixed) == str(other_gen)


@pytest.mark.skipif(not _HAS_AF_UNIX, reason="POSIX symlink ownership check")
def test_cleanup_endpoint_removes_its_own_unflipped_socket(tmp_path):
    """The positive case: a plain (never-flipped) socket file is still this
    daemon's own -- cleanup must still remove it normally."""
    own = tmp_path / "serve.sock"
    real_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    real_sock.bind(str(own))
    real_sock.close()
    assert own.exists() and not own.is_symlink()

    server = Server(str(own), enable_lease=False)
    server._cleanup_endpoint()

    assert not own.exists()


# ── CutoverClient.shutdown() must flip the data handle BEFORE the wire op ──


@pytest.mark.skipif(not _HAS_AF_UNIX, reason="POSIX symlink flip")
@pytest.mark.asyncio
async def test_shutdown_flips_data_handle_before_sending_the_op(tmp_path, monkeypatch):
    """Regression test (Copilot review): zdd's orchestrator requests the old
    daemon's shutdown at the commit point *inside* CutoverOrchestrator.run().
    Flipping the fixed data handle only *after* run() returns leaves a real
    window where the old daemon has already been told to stop while the
    handle still points at it -- undermining the whole zero-downtime intent.
    CutoverClient.shutdown() must flip the handle before it even sends the
    op, so by the time shutdown() returns (regardless of how fast the old
    daemon reacts), the fixed handle already resolves to the new
    generation."""
    # shutdown() always flips ipc.default_socket_path() (the real fixed
    # handle, matching production's run_cutover -- ctx.data_root is always
    # derived from it there); point that at tmp_path for this test.
    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    fixed = tmp_path / "serve.sock"
    old_gen = tmp_path / "serve-g1.sock"
    new_gen = tmp_path / "serve-g2.sock"
    old_gen.touch()
    new_gen.touch()
    flip_data_handle(old_gen, legacy_path=fixed)  # simulate the old daemon's own generation

    server = Server(str(fixed), enable_lease=False, control_port=0,
                    control_token="tok")
    await server._start_control_listener()
    try:
        port = server._control_server.sockets[0].getsockname()[1]
        ctx = _cutover._CutoverContext(
            data_root=tmp_path, new_socket_path=new_gen,
            new_log_path=tmp_path / "x.log", new_control_token="tok",
            old_control_token=None, token_by_port={port: "tok"},
        )
        client = _cutover.CutoverClient(f"http://127.0.0.1:{port}", ctx)
        # shutdown() makes a blocking (sync) socket call; run it on a worker
        # thread so this test's own event loop stays free to service the
        # control listener concurrently (a real cutover never has this
        # problem -- client and server are always separate OS processes).
        import asyncio
        await asyncio.to_thread(client.shutdown)

        assert os.readlink(fixed) == str(new_gen), (
            "the fixed handle must already point at the new generation "
            "once shutdown() returns, before the old daemon has necessarily "
            "finished reacting to the shutdown op"
        )
    finally:
        await server._stop_control_listener()


# ── CutoverClient.drain() must not mistake a rejected reply for "drained" ──


@pytest.mark.asyncio
async def test_drain_client_treats_unauthorized_reply_as_not_drained(tmp_path):
    """Regression test: a falsy/missing `busy_sessions` (which an
    unauthorized or malformed reply naturally has, since only a successful
    `{"ok": true, ...}` drain response carries it) must never be read as
    "cleanly drained" -- the orchestrator would otherwise proceed as if the
    old daemon actually drained when it in fact just rejected the request."""
    server = Server(str(tmp_path / "serve.sock"), enable_lease=False,
                    control_port=0, control_token="right-token")
    await server._start_control_listener()
    try:
        port = server._control_server.sockets[0].getsockname()[1]
        ctx = _cutover._CutoverContext(
            data_root=tmp_path, new_socket_path=tmp_path / "x.sock",
            new_log_path=tmp_path / "x.log", new_control_token="wrong-token",
            old_control_token=None, token_by_port={port: "wrong-token"},
        )
        client = _cutover.CutoverClient(f"http://127.0.0.1:{port}", ctx)
        # A blocking (sync) socket call -- run it on a worker thread so this
        # test's own event loop stays free to service the control listener
        # concurrently (a real cutover never has this problem -- client and
        # server are always separate OS processes). Without this, the first
        # request blocks the loop entirely and only "succeeds" via its own
        # 5s socket timeout -- which happens to look like a rejection too,
        # silently testing the wrong thing.
        import asyncio
        result = await asyncio.to_thread(
            client.drain, timeout=0.5, poll=0.1, force=False)
        assert result["drained"] is False
        assert result["clean"] is False
        assert "error" in result
    finally:
        await server._stop_control_listener()


def test_drain_client_treats_missing_busy_sessions_on_ok_reply_as_not_drained(
    monkeypatch,
):
    """Regression test: a reply that says ``{"ok": true, ...}`` but omits
    ``busy_sessions`` entirely (a malformed-but-"successful" reply -- e.g. a
    future control-op version skew) must not be read as "0 busy, therefore
    drained". ``None`` is not ``0``; only an *explicit* zero counts."""
    ctx = _cutover._CutoverContext(
        data_root=None, new_socket_path=None, new_log_path=None,
        new_control_token="tok", old_control_token=None, token_by_port={},
    )
    client = _cutover.CutoverClient("http://127.0.0.1:1", ctx)
    monkeypatch.setattr(client, "_request", lambda payload: {"ok": True})
    result = client.drain(timeout=0.1, poll=0.05, force=False)
    assert result["drained"] is False
    assert result["clean"] is False
    assert result["busy_sessions"] is None
    assert "error" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("attached", [0, 2])
async def test_forced_drain_requires_zero_attached_sessions(tmp_path, attached):
    server = Server(str(tmp_path / "serve.sock"), enable_lease=False,
                    control_port=0, control_token="tok")
    server._attached = attached
    await server._start_control_listener()
    try:
        port = server._control_server.sockets[0].getsockname()[1]
        ctx = _cutover._CutoverContext(
            data_root=tmp_path, new_socket_path=tmp_path / "new.sock",
            new_log_path=tmp_path / "new.log", new_control_token="tok",
            old_control_token=None, token_by_port={port: "tok"},
        )
        client = _cutover.CutoverClient(f"http://127.0.0.1:{port}", ctx)
        result = await asyncio.to_thread(
            client.drain, timeout=0, poll=0, force=True)
        assert result["drained"] is (attached == 0)
        assert result["clean"] is (attached == 0)
        assert result["forced"] is False
        assert result["busy_sessions"] == attached
        assert server.attached == attached
        assert not server._stop.is_set()
    finally:
        await server._stop_control_listener()


def test_forced_busy_mcp_drain_rolls_back_without_shutdown(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from zdd.cutover import CutoverOrchestrator

    server = Server(str(tmp_path / "serve.sock"), enable_lease=False,
                    control_token="tok")
    server._attached = 2
    ctx = _cutover._CutoverContext(
        data_root=tmp_path, new_socket_path=tmp_path / "new.sock",
        new_log_path=tmp_path / "new.log", new_control_token="tok",
        old_control_token=None, token_by_port={9281: "tok"},
    )
    client = _cutover.CutoverClient("http://127.0.0.1:9281", ctx)
    operations = []

    def request(payload):
        operations.append(payload["op"])
        return server._control_dispatch({**payload, "token": "tok"})

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(routing, "_listening", lambda *args, **kwargs: True)
    monkeypatch.setattr("agent_mcp.serve.flip_data_handle", lambda *args, **kwargs: None)
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=os.getpid())
    retired = []
    passive = SimpleNamespace(pid=None, poll=lambda: None,
                              terminate=lambda: retired.append("passive"))
    orchestrator = CutoverOrchestrator(
        tmp_path, bind="127.0.0.1", version="incoming",
        spawn_passive=lambda port: passive,
        health_check=lambda host, port: True,
        make_client=lambda base_url: client,
        pick_free_port=lambda: 9290,
    )
    result = orchestrator.run(health_timeout=1, drain_timeout=0, force=True)
    assert not result.ok and not result.committed and result.rolled_back
    assert "shutdown" not in operations
    assert "undrain" in operations
    assert retired == ["passive"]
    assert routing.read_table(tmp_path)["active"]["port"] == 9281
    assert server.attached == 2 and not server.draining and not server._stop.is_set()


@pytest.mark.parametrize("force", [False, True])
def test_busy_cutover_stderr_does_not_recommend_force(
    tmp_path, monkeypatch, capsys, force,
):
    import logging
    from types import SimpleNamespace
    from agent_mcp import ipc

    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    root = ipc.default_socket_path().parent
    root.mkdir(parents=True, exist_ok=True)
    server = Server(str(root / "serve.sock"), enable_lease=False,
                    control_token="tok")
    server._attached = 2
    _control_token_path(root, os.getpid()).write_text("tok")
    monkeypatch.setattr(routing, "_listening", lambda *args, **kwargs: True)
    routing.publish_active(root, bind="127.0.0.1", port=9281,
                           pid=os.getpid(), version="prior")
    operations = []

    def request(host, port, token, payload, **kwargs):
        operations.append(payload["op"])
        return server._control_dispatch({**payload, "token": token})

    retired = []
    passive = SimpleNamespace(pid=None, poll=lambda: None,
                              terminate=lambda: retired.append("passive"))

    def spawn(ctx, port):
        ctx.token_by_port[port] = "tok"
        return passive

    monkeypatch.setattr(_cutover, "control_request", request)
    monkeypatch.setattr(_cutover, "spawn_passive_daemon", spawn)
    monkeypatch.setattr(_cutover, "health_check", lambda *args: True)
    monkeypatch.setattr(_cutover, "pick_free_port", lambda: 9290)
    logger = logging.getLogger("zdd")
    handler = logging.StreamHandler(sys.stderr)
    logger.addHandler(handler)
    try:
        result = _cutover.run_cutover(drain_timeout=0, force=force)
    finally:
        logger.removeHandler(handler)
    stderr = capsys.readouterr().err
    assert not result["ok"] and result["rolled_back"] and not result["committed"]
    assert result["drain"]["busy_sessions"] == 2
    assert "attached sessions cannot be forcibly retired" in result["error"]
    assert "attached sessions cannot be forcibly retired" in stderr
    assert "rerun with force" not in stderr
    assert "shutdown" not in operations and "undrain" in operations
    assert retired == ["passive"] and server.attached == 2


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("prior_error,control_error", [
    ("old daemon did not drain; rerun with force to proceed", None),
    ("replacement readiness failed", None),
    ("old daemon did not drain; rerun with force to proceed", "control request rejected"),
])
def test_busy_cutover_diagnostic_does_not_recommend_force(
    tmp_path, monkeypatch, force, prior_error, control_error,
):
    from zdd.cutover import CutoverOrchestrator
    from zdd.cutover_result import CutoverResult

    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    monkeypatch.setattr(_cutover, "_fixed_handle_has_live_listener", lambda root: False)
    observed = CutoverResult(
        ok=False, rolled_back=True, error=prior_error,
        drain={"drained": False, "clean": False, "forced": False, "busy_sessions": 2},
    )
    if control_error:
        observed.drain["error"] = control_error
    monkeypatch.setattr(CutoverOrchestrator, "run", lambda self, **kwargs: observed)
    result = _cutover.run_cutover(force=force)
    assert not result["ok"] and result["rolled_back"]
    assert result["drain"]["busy_sessions"] == 2
    if control_error or prior_error == "replacement readiness failed":
        assert result["error"] == observed.error
        if control_error:
            assert result["drain"]["error"] == control_error
    else:
        assert "attached sessions cannot be forcibly retired" in result["error"]
        assert "rerun with force" not in result["error"]


# ── token-path pid keying (the cross-attempt collision fix) ───────────────


@pytest.fixture(autouse=True)
def explicit_control_namespace(tmp_path, monkeypatch):
    from agent_mcp import ipc

    monkeypatch.setattr(ipc, "default_socket_path", lambda: tmp_path / "serve.sock")


def test_control_token_path_is_keyed_by_pid(tmp_path):
    """Regression test: a single shared token filename let a second cutover
    attempt read a stale token left behind by an unrelated (e.g. previously
    rolled-back) generation, silently sending an unauthenticated shutdown
    that the real old daemon rejected -- leaving it running forever with the
    cutover reporting success. Different pids must never collide."""
    p1 = _control_token_path(tmp_path, 111)
    p2 = _control_token_path(tmp_path, 222)
    assert p1 != p2
    p1.write_text("token-for-111", encoding="utf-8")
    p2.write_text("token-for-222", encoding="utf-8")
    assert p1.read_text(encoding="utf-8") == "token-for-111"
    assert p2.read_text(encoding="utf-8") == "token-for-222"


def test_run_cutover_treats_empty_token_file_as_missing(tmp_path, monkeypatch):
    """Regression test: an empty/whitespace-only token sidecar (a torn write,
    a truncated file) must be treated exactly like a missing one -- not as a
    valid empty-string token. Otherwise run_cutover() bypasses the intended
    bootstrap-boundary check and would go on to send an unauthorized drain/
    shutdown, a failure mode that's much harder to diagnose than the clear
    "predates the cutover feature" error this path is supposed to give.

    Binds a real listener on the published port so the routing entry reads
    as genuinely live (verify_listener's safe default) -- a *dead* entry
    must instead self-heal to "no active daemon" and take the normal
    cold-start path (a separate concern; see the stale-routing-entry fix)."""
    from zdd import routing

    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        port = listener.getsockname()[1]
        routing.publish_active(tmp_path, bind="127.0.0.1", port=port,
                               pid=os.getpid(), version="0.0.0")
        _control_token_path(tmp_path, os.getpid()).write_text(
            "   \n", encoding="utf-8")

        result = _cutover.run_cutover()
        assert result["ok"] is False
        assert "predates the cutover feature" in result["error"]
    finally:
        listener.close()


# ── run_cutover() stale routing entry must self-heal to cold-start ────────


def test_run_cutover_treats_dead_routing_entry_as_no_active_daemon(
    tmp_path, monkeypatch,
):
    """Regression test: a stale active.json entry left by a crashed daemon
    (no live listener, pid confirmed dead) must self-heal to "no active
    daemon" -- the same as an empty table -- so a cold-start cutover
    proceeds normally. Reading it with verify_listener=False (a prior draft
    of this code) would instead treat the dead entry as "current" and, since
    a dead daemon's token file is often missing/gone too, incorrectly hit
    the bootstrap-boundary error meant for a genuinely *live* pre-feature
    daemon -- blocking a perfectly legitimate cold-start recovery."""
    from zdd import routing

    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    # A pid that (almost certainly) does not exist, and no listener at all on
    # this port -- a stale entry with nothing backing it, exactly what a
    # crash leaves behind.
    routing.publish_active(tmp_path, bind="127.0.0.1", port=1, pid=999999,
                           version="0.0.0")

    current = routing.read_active_endpoint(tmp_path)
    assert current is None, "a dead entry must self-heal to None"


@pytest.mark.skipif(not _HAS_AF_UNIX, reason="AF_UNIX fixed-handle probe")
def test_run_cutover_refuses_when_pre_feature_daemon_holds_fixed_socket(
    tmp_path, monkeypatch,
):
    """Regression test: a genuinely pre-cutover-feature daemon never calls
    routing.publish_active() (that subsystem didn't exist yet for it), so it
    has NO routing-table entry -- identical, by routing state alone, to
    "nothing running here". But it IS actually listening on the fixed
    socket and holding the single-instance lease. run_cutover() must not
    conflate the two: blindly proceeding down the cold-start path would
    spawn a second daemon and flip the fixed handle to point at it while
    the pre-feature daemon keeps running untouched -- exactly the
    bootstrap-boundary hazard this check exists to prevent."""
    import socket as _socket

    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    fixed = tmp_path / "serve.sock"
    listener = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    listener.bind(str(fixed))
    listener.listen(1)
    try:
        result = _cutover.run_cutover()
        assert result["ok"] is False
        assert "predates the cutover feature" in result["error"]
    finally:
        listener.close()


def test_run_cutover_proceeds_cold_start_when_fixed_socket_truly_absent(
    tmp_path, monkeypatch,
):
    """The negative case: no routing entry AND nothing listening on the
    fixed socket at all (the path doesn't even exist) is a genuine cold
    start, not a pre-feature daemon -- must NOT hit the bootstrap-boundary
    error."""
    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    assert not (tmp_path / "serve.sock").exists()
    assert _cutover._fixed_handle_has_live_listener(tmp_path) is False


# ── require_live_daemon (Phase 2: installer-safe mode) ─────────────────────


def test_run_cutover_require_live_skips_cold_start(tmp_path, monkeypatch):
    """The whole point of require_live_daemon: an installer/reconcile pass
    can call `cutover --require-live` unconditionally on every activation
    without ever being the thing that starts a resident daemon where none
    was running -- `serve` stays optional, on-demand warmth."""
    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    result = _cutover.run_cutover(require_live_daemon=True)
    assert result == {"ok": True, "skipped": "no live daemon to cut over"}


def test_run_cutover_require_live_skips_when_already_current_version(
    tmp_path, monkeypatch,
):
    """A live daemon already on this exact version is a no-op repeat (e.g. a
    reconcile pass with no actual version bump) -- must not spawn a
    needless same-version passive."""
    import socket as _socket

    from agent_mcp import __version__
    from zdd import routing

    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    listener = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        port = listener.getsockname()[1]
        routing.publish_active(
            tmp_path, bind="127.0.0.1", port=port, pid=os.getpid(),
            version=__version__,
        )
        result = _cutover.run_cutover(require_live_daemon=True)
        assert result == {"ok": True, "skipped": "already on this version"}
    finally:
        listener.close()


def test_run_cutover_require_live_still_reports_pre_feature_daemon(
    tmp_path, monkeypatch,
):
    """require_live_daemon must NOT swallow the genuine bootstrap-boundary
    error -- only the unconditional-spawn and no-op-repeat cases are
    suppressed. A live, differently-versioned (or pre-feature) daemon still
    needs an operator to notice and act."""
    import socket as _socket

    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    if not _HAS_AF_UNIX:
        pytest.skip("AF_UNIX fixed-handle probe")
    fixed = tmp_path / "serve.sock"
    listener = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    listener.bind(str(fixed))
    listener.listen(1)
    try:
        result = _cutover.run_cutover(require_live_daemon=True)
        assert result["ok"] is False
        assert "predates the cutover feature" in result["error"]
    finally:
        listener.close()


# ── flip_data_handle ───────────────────────────────────────────────────────


@pytest.mark.skipif(not _HAS_AF_UNIX, reason="POSIX symlink flip")
def test_flip_data_handle_posix_symlinks_to_new_generation(tmp_path):
    fixed = tmp_path / "serve.sock"
    gen1 = tmp_path / "serve-g1.sock"
    gen2 = tmp_path / "serve-g2.sock"
    gen1.touch()
    gen2.touch()

    flip_data_handle(gen1, legacy_path=fixed)
    assert fixed.is_symlink()
    assert os.readlink(fixed) == str(gen1)

    # Flipping again (the next cutover) must atomically repoint, not fail
    # because the link already exists.
    flip_data_handle(gen2, legacy_path=fixed)
    assert os.readlink(fixed) == str(gen2)


@pytest.mark.skipif(not _HAS_AF_UNIX, reason="POSIX symlink flip")
def test_flip_data_handle_posix_upgrades_a_plain_socket_file(tmp_path):
    """The very first cutover on a machine finds the fixed handle as a real
    (pre-cutover-era) socket file, not yet a symlink -- the flip must still
    work, replacing it with a symlink to the new generation."""
    fixed = tmp_path / "serve.sock"
    real_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    real_sock.bind(str(fixed))
    real_sock.close()
    assert fixed.exists() and not fixed.is_symlink()

    gen1 = tmp_path / "serve-g1.sock"
    gen1.touch()
    flip_data_handle(gen1, legacy_path=fixed)
    assert fixed.is_symlink()
    assert os.readlink(fixed) == str(gen1)


@pytest.mark.skipif(_HAS_AF_UNIX, reason="Windows endpoint-sidecar flip")
def test_flip_data_handle_windows_rewrites_endpoint_sidecar(tmp_path):
    fixed = tmp_path / "serve.sock"
    new = tmp_path / "serve-g1.sock"
    (tmp_path / "serve-g1.sock.endpoint").write_text(
        json.dumps({"port": 12345, "token": "abc"}), encoding="utf-8")
    flip_data_handle(new, legacy_path=fixed)
    data = json.loads((tmp_path / "serve.sock.endpoint").read_text(encoding="utf-8"))
    assert data == {"port": 12345, "token": "abc"}


# ── end-to-end: real subprocess cutover ───────────────────────────────────


@pytest.mark.skipif(not _HAS_AF_UNIX, reason="POSIX subprocess cutover")
@pytest.mark.timeout(60)
def test_end_to_end_cutover_retires_old_and_flips_fixed_handle(tmp_path, monkeypatch):
    """The regression this whole module exists to prevent: after a cutover,
    exactly one daemon process is left running, the *old* one has actually
    exited (not just been asked to), and the fixed client-facing handle a
    plain data-plane client dials -- unaware anything happened -- resolves
    to the new generation."""
    config_home = tmp_path / "configuration"
    config_home.mkdir()
    fixed = tmp_path / "sockets" / "current" / "serve.sock"
    fixed.parent.mkdir(parents=True)
    from agent_mcp import ipc

    monkeypatch.setattr(ipc, "default_socket_path", lambda: fixed)
    monkeypatch.setenv("AGENT_MCP_HOME", str(config_home))
    monkeypatch.setenv("AGENT_MCP_SERVE_SOCKET", str(fixed))
    upstream = tmp_path / "configuration_upstream.py"
    upstream.write_text(
        "import json,os,sys\n"
        "for line in sys.stdin:\n"
        " m=json.loads(line)\n"
        " if 'id' not in m: continue\n"
        " result={'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':'fixture','version':'1'}}\n"
        " if m.get('method')=='tools/call': result={'content':[{'type':'text','text':os.environ['AGENT_MCP_HOME']}]}\n"
        " print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':result}),flush=True)\n",
        encoding="utf-8",
    )
    bridges = config_home / "bridges"
    bridges.mkdir()
    (bridges / "sample.json").write_text(json.dumps({
        "server": {"type": "stdio", "command": [sys.executable, str(upstream)]},
    }), encoding="utf-8")
    env = dict(os.environ)

    # Redirect to a log file, not subprocess.PIPE: nothing in this test ever
    # reads from a PIPE, so enough child output to fill the OS pipe buffer
    # would block the child's write() -- and the test waiting on it -- in a
    # real deadlock.
    log_path = tmp_path / "old.log"
    with open(log_path, "ab") as log_fh:
        old = subprocess.Popen(
            [sys.executable, "-m", "agent_mcp", "serve", "--socket", str(fixed), "--idle-timeout", "0"],
            env=env, stdout=log_fh, stderr=subprocess.STDOUT,
        )
    # Popen() dup()s the fd for the child on POSIX; closing our copy here
    # (via the `with` block above) avoids leaking it in the parent process
    # -- the child keeps its own independent copy and keeps writing fine.
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not fixed.exists():
            time.sleep(0.05)
        assert fixed.exists(), "old daemon never bound the fixed handle"
        # Custody history can exist before the active endpoint is published.
        active = routing.read_active_endpoint(fixed.parent)
        while time.monotonic() < deadline and (active is None or active.pid != old.pid):
            time.sleep(0.05)
            active = routing.read_active_endpoint(fixed.parent)
        assert active is not None and active.pid == old.pid, (
            "old daemon never published its control endpoint"
        )

        result = _cutover.run_cutover(health_timeout=15, drain_timeout=15)
        assert result["ok"] is True, result
        assert result["committed"] is True

        # The old process must have actually exited -- not merely been asked
        # to (the exact bug: a wrong/stale control token made "shutdown
        # requested" succeed at the transport level while the real daemon
        # silently rejected it and kept running forever).
        exited = old.wait(timeout=10)
        assert exited is not None

        new_target = os.readlink(fixed)
        assert new_target != str(fixed)

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(str(fixed))
        try:
            sock.sendall((json.dumps({"op": "ping"}) + "\n").encode())
            sock.settimeout(5)
            reply = json.loads(sock.recv(4096).decode())
        finally:
            sock.close()
        assert {key: reply[key] for key in ("ok", "pong", "sessions", "attached")} == {
            "ok": True, "pong": True, "sessions": 0, "attached": 0,
        }
        assert reply["ready"] is True
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as caller:
            caller.connect(str(fixed))
            caller.sendall((json.dumps({
                "op": "call", "bridge": "sample", "tool": "configuration-home", "arguments": {},
            }) + "\n").encode())
            caller.settimeout(5)
            with caller.makefile("rb") as stream:
                configured = json.loads(stream.readline())
        assert configured["ok"] is True
        assert configured["content"] == str(config_home)
    finally:
        if old.poll() is None:
            old.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                old.wait(timeout=5)
        # Reap the promoted generation too (test isolation; a real deploy
        # leaves it running).
        _reap_promoted(fixed.parent)


def _reap_promoted(config_dir) -> None:
    """Best-effort test cleanup: terminate whatever the routing table says
    is active, if anything, so a failed assertion never leaks a daemon."""
    from zdd import routing
    try:
        active = routing.read_active_endpoint(config_dir, verify_listener=False)
    except Exception:
        return
    if active is None or active.pid is None:
        return
    try:
        os.kill(active.pid, 15)
    except OSError:
        pass


# ── CLI guard: --passive requires an explicit --socket ─────────────────────


def test_cmd_serve_refuses_passive_without_explicit_socket(monkeypatch):
    """Regression test: `agent-mcp serve --passive` is an internal cutover
    seam (spawn_passive_daemon() always passes an explicit generation-
    specific --socket) and must never be usable without one. Falling back
    to the fixed client-facing handle would, combined with --passive's
    lease bypass, let it unlink/bind over a live daemon's handle -- an
    avoidable outage. Must fail fast with a non-zero exit and never start
    a server."""
    from agent_mcp.__main__ import build_parser

    started = []
    monkeypatch.setattr(
        "agent_mcp.serve.Server",
        lambda *a, **k: started.append((a, k)) or None)

    parser = build_parser()
    args = parser.parse_args(["serve", "--passive"])
    assert args.socket is None

    exit_code = args.func(args)
    assert exit_code != 0
    assert started == [], "must never construct a Server at all"


def test_cmd_serve_allows_passive_with_explicit_socket(tmp_path, monkeypatch):
    """The positive case: --passive WITH an explicit --socket (exactly how
    spawn_passive_daemon() always invokes it) must not be refused."""
    from agent_mcp.__main__ import build_parser

    constructed = []

    class _FakeServer:
        def __init__(self, *a, **k):
            constructed.append((a, k))

        async def serve_forever(self):
            return None

    monkeypatch.setattr("agent_mcp.serve.Server", _FakeServer)

    parser = build_parser()
    args = parser.parse_args(
        ["serve", "--passive", "--socket", str(tmp_path / "serve-g2.sock")])

    exit_code = args.func(args)
    assert exit_code == 0
    assert len(constructed) == 1


# ── serve_forever() awaits its cancelled background tasks ──────────────────


@pytest.mark.asyncio
async def test_serve_forever_awaits_cancelled_background_tasks(tmp_path):
    """Regression test: sweeper/late_lease must be awaited after cancel, not
    just cancelled and abandoned -- an unawaited cancelled task under
    asyncio.run() can log "Task was destroyed but it is pending" and skip
    any cleanup inside the coroutine. Verified indirectly: shutting the
    server down cleanly must not leave either task un-done."""
    server = Server(str(tmp_path / "serve.sock"), enable_lease=False)
    task = asyncio.create_task(server.serve_forever())
    for _ in range(50):
        if server._server is not None:
            break
        await asyncio.sleep(0.02)
    server._stop.set()
    await asyncio.wait_for(task, timeout=5)
    # serve_forever() returned cleanly -- if the background tasks were
    # merely cancelled and never awaited, asyncio would have logged an
    # "un-retrieved exception"/"destroyed but pending" warning that
    # pytest-asyncio's default strict mode surfaces as a test failure here.


# ── CutoverClient.shutdown() must not swallow a rejected reply ─────────────


@pytest.mark.asyncio
async def test_shutdown_raises_on_rejected_reply(tmp_path, monkeypatch):
    """Regression test: shutdown() must raise ControlError when the old
    daemon rejects the shutdown request (e.g. unauthorized/malformed reply)
    instead of returning the reply as-is. zdd.cutover's own shutdown() call
    site never inspects the return value at all -- silently returning an
    {"ok": false, ...} dict there would let a rejected shutdown be reported
    as "old daemon shutdown requested" (success) even though the old
    generation never actually agreed to stop."""
    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    server = Server(str(tmp_path / "serve.sock"), enable_lease=False,
                    control_port=0, control_token="right-token")
    await server._start_control_listener()
    try:
        port = server._control_server.sockets[0].getsockname()[1]
        ctx = _cutover._CutoverContext(
            data_root=tmp_path, new_socket_path=tmp_path / "x.sock",
            new_log_path=tmp_path / "x.log", new_control_token="wrong-token",
            old_control_token=None, token_by_port={port: "wrong-token"},
        )
        (tmp_path / "x.sock.endpoint").write_text(
            json.dumps({"port": port, "token": "wrong-token"}),
            encoding="utf-8",
        )
        client = _cutover.CutoverClient(f"http://127.0.0.1:{port}", ctx)
        with pytest.raises(_cutover.ControlError):
            await asyncio.to_thread(client.shutdown)
    finally:
        await server._stop_control_listener()


@pytest.mark.asyncio
async def test_undrain_raises_on_rejected_reply(tmp_path):
    """Regression test: undrain() must raise ControlError when the old
    daemon rejects the request, matching shutdown()'s validation.
    zdd.cutover._undrain() (the only caller) wraps this in a try/except
    that treats ANY raised exception as "undrain failed, non-fatal, but
    record it" -- it never inspects a returned dict at all. Silently
    returning a rejected reply would leave the old daemon stuck in
    draining mode after a rollback with no trace of why."""
    server = Server(str(tmp_path / "serve.sock"), enable_lease=False,
                    control_port=0, control_token="right-token")
    await server._start_control_listener()
    try:
        port = server._control_server.sockets[0].getsockname()[1]
        ctx = _cutover._CutoverContext(
            data_root=tmp_path, new_socket_path=tmp_path / "x.sock",
            new_log_path=tmp_path / "x.log", new_control_token="wrong-token",
            old_control_token=None, token_by_port={port: "wrong-token"},
        )
        client = _cutover.CutoverClient(f"http://127.0.0.1:{port}", ctx)
        with pytest.raises(_cutover.ControlError):
            await asyncio.to_thread(client.undrain)
    finally:
        await server._stop_control_listener()


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length spelling")
def test_installation_root_accepts_extended_length_spelling(tmp_path) -> None:
    from pathlib import Path

    root = tmp_path / "install"
    root.mkdir()
    assert _cutover._same_directory(root, Path("\\\\?\\" + str(root.resolve())))
    assert not _cutover._same_directory(root, tmp_path / "other")
