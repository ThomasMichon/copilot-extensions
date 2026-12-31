"""Tests for zombie-proof serve lifecycle and scoped CLI warm MCP reuse."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agent_mcp import __main__ as cli
from agent_mcp import warm_cli
from agent_mcp.config import parse_config
from agent_mcp.ipc import _HAS_AF_UNIX, _endpoint_path
from agent_mcp.serve import Server, WarmPool, request_via_socket, serve_socket_if_available

# Minimal stdio MCP server that returns its own PID on `whoami` so tests can
# prove whether two CLI invocations reused the exact same warm upstream child.
_PID_CHILD = (
    "import os,sys,json\n"
    "for line in sys.stdin:\n"
    "    line=line.strip()\n"
    "    if not line: continue\n"
    "    m=json.loads(line)\n"
    "    mid=m.get('id'); method=m.get('method')\n"
    "    if mid is None: continue\n"
    "    if method=='initialize':\n"
    "        r={'protocolVersion':'2025-06-18','capabilities':{},"
    "'serverInfo':{'name':'pid-echo'}}\n"
    "    elif method=='tools/list':\n"
    "        r={'tools':[{'name':'whoami','description':'Return child PID',"
    "'inputSchema':{'type':'object','properties':{'tag':{'type':'string'}}}}]}\n"
    "    elif method=='tools/call':\n"
    "        a=m.get('params',{}).get('arguments',{})\n"
    "        r={'content':[{'type':'text','text':json.dumps({'pid':os.getpid(),'args':a,'cred':os.environ.get('AGENT_MCP_TEST_CRED')})}]}\n"
    "    else:\n"
    "        r={}\n"
    "    sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':mid,'result':r})+'\\n')\n"
    "    sys.stdout.flush()\n"
)


def _write_bridge(tmp_path: Path, name: str = "pidbridge.yaml") -> Path:
    cfg = {
        "server": {"type": "stdio", "command": [sys.executable, "-c", _PID_CHILD]},
        "auth": {"kind": "none"},
    }
    path = tmp_path / name
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


async def _wait_ready(sock: Path, timeout: float = 3.0) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if serve_socket_if_available(str(sock)) is not None:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"server never bound {sock}")


async def test_ping_does_not_defeat_idle_eviction(tmp_path: Path) -> None:
    """Repeated health pings must not keep an otherwise idle host alive."""
    sock = tmp_path / "serve.sock"
    server = Server(sock, idle_timeout=0.6, enable_lease=False, publish_control=False)
    task = asyncio.create_task(server.serve_forever())
    try:
        await _wait_ready(sock)
        before = server._last_active
        await asyncio.sleep(0.05)
        reply = await request_via_socket(sock, {"op": "ping"}, skip_admission=True)
        assert reply and reply["ok"] is True
        assert server._last_active == before
        await asyncio.wait_for(task, timeout=3.0)
    finally:
        if not task.done():
            server.stop()
            await asyncio.wait_for(task, timeout=2.0)
    assert serve_socket_if_available(str(sock)) is None


async def test_max_lifetime_evicts_idle_host(tmp_path: Path) -> None:
    """A host with max_lifetime self-evicts once the ceiling passes."""
    sock = tmp_path / "serve.sock"
    server = Server(
        sock, idle_timeout=60.0, max_lifetime=0.2,
        enable_lease=False, publish_control=False,
    )
    task = asyncio.create_task(server.serve_forever())
    try:
        await _wait_ready(sock)
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        if not task.done():
            server.stop()
            await asyncio.wait_for(task, timeout=2.0)


async def test_warmpool_bounded_eviction_on_hung_close_and_active_lease() -> None:
    """A hung __aexit__ or stuck active lease must not wedge WarmPool eviction."""
    pool = WarmPool(idle_timeout=0.05, evict_timeout=0.1, close_timeout=0.1)

    class _HungSession:
        cfg = parse_config({"server": {"type": "http", "url": "http://127.0.0.1:9"}, "auth": {"kind": "none"}})

        async def __aexit__(self, *_: Any) -> None:
            await asyncio.sleep(60.0)

    class _GoodSession:
        cfg = parse_config({"server": {"type": "http", "url": "http://127.0.0.1:9"}, "auth": {"kind": "none"}})
        closed = False

        async def __aexit__(self, *_: Any) -> None:
            self.closed = True

    from agent_mcp.warm_pool import _WarmEntry

    hung_entry = _WarmEntry(_HungSession())  # type: ignore[arg-type]
    hung_entry.active = 1
    hung_entry.idle.clear()
    good_sess = _GoodSession()
    good_entry = _WarmEntry(good_sess)  # type: ignore[arg-type]
    good_entry.last_used = time.monotonic() - 10.0

    pool._entries["hung"] = hung_entry
    pool._entries["good"] = good_entry
    pool._key_locks["hung"] = asyncio.Lock()
    pool._key_locks["good"] = asyncio.Lock()

    # sweep_idle evicts the idle good entry without hanging on the stuck one.
    await asyncio.wait_for(pool.sweep_idle(), timeout=1.0)
    assert good_sess.closed is True
    assert "good" not in pool._entries

    # close_all bounds the stuck active lease + hung __aexit__ and drops it.
    await asyncio.wait_for(pool.close_all(), timeout=1.5)
    assert pool.size == 0


async def test_server_close_bounds_hung_busy_connection(tmp_path: Path) -> None:
    """Shutdown cancels a wedged busy handler after close_grace and cleans up."""
    sock = tmp_path / "serve.sock"
    server = Server(
        sock, idle_timeout=0, close_grace=0.15,
        enable_lease=False, publish_control=False,
    )
    entered = asyncio.Event()
    orig_dispatch = server._dispatch

    async def _slow_dispatch(req: dict[str, Any]) -> dict[str, Any]:
        if req.get("op") == "call":
            entered.set()
            await asyncio.sleep(60.0)
        return await orig_dispatch(req)

    server._dispatch = _slow_dispatch  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve_forever())
    await _wait_ready(sock)

    bridge = _write_bridge(tmp_path)
    caller = asyncio.create_task(
        request_via_socket(sock, {"op": "call", "bridge": str(bridge), "tool": "t"}, skip_admission=True)
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    server.stop()
    await asyncio.wait_for(task, timeout=2.0)
    with pytest.raises(Exception):
        await asyncio.wait_for(caller, timeout=2.0)
    assert serve_socket_if_available(str(sock)) is None


def test_resolve_warm_scope_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MCP_WARM_SCOPE", raising=False)
    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID", raising=False)
    assert warm_cli.resolve_warm_scope() == "default"
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "abc-123")
    assert warm_cli.resolve_warm_scope() == "session:abc-123"
    monkeypatch.setenv("AGENT_MCP_WARM_SCOPE", "env-scope")
    assert warm_cli.resolve_warm_scope() == "env-scope"
    assert warm_cli.resolve_warm_scope("explicit") == "explicit"


def test_owner_pid_watchdog_triggers_on_process_exit() -> None:
    fired = threading.Event()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.15)"])
    stop_event, _ = warm_cli._install_owner_watchdog(
        child.pid, fired.set, interval=0.05, grace=0.0,
    )
    try:
        child.wait(timeout=5.0)
        assert fired.wait(timeout=3.0) is True
    finally:
        stop_event.set()


def test_cli_warm_call_tools_isolation_and_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """End-to-end: call --warm reuses one child PID per scope, isolates across
    scopes, serves tools --warm, and cleans up via warm stop."""
    home = tmp_path / "mcp-home"
    home.mkdir()
    monkeypatch.setenv("AGENT_MCP_HOME", str(home))
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1")
    monkeypatch.delenv("AGENT_MCP_CALL_WARM", raising=False)
    bridge = _write_bridge(tmp_path)

    try:
        # 1. Two calls in scope A reuse the exact same upstream child PID.
        assert cli.main([
            "call", "--warm", "--warm-scope", "scope-a", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"first"}',
        ]) == 0
        out1 = json.loads(capsys.readouterr().out)

        assert cli.main([
            "call", "--warm", "--warm-scope", "scope-a", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"second"}',
        ]) == 0
        out2 = json.loads(capsys.readouterr().out)
        assert out1["pid"] == out2["pid"]
        assert out1["args"] == {"tag": "first"}
        assert out2["args"] == {"tag": "second"}

        # 2. `tools --warm --json` and `--tool whoami` query the warm host.
        assert cli.main([
            "tools", "--warm", "--warm-scope", "scope-a", "--json", str(bridge),
        ]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert [t["name"] for t in listed["tools"]] == ["whoami"]

        assert cli.main([
            "tools", "--warm", "--warm-scope", "scope-a", "--tool", "whoami",
            "--json", str(bridge),
        ]) == 0
        described = json.loads(capsys.readouterr().out)
        assert described["tool"]["name"] == "whoami"
        assert "tag" in described["tool"]["inputSchema"]["properties"]

        # 3. A different scope gets its own isolated warm host and child PID.
        assert cli.main([
            "call", "--warm", "--warm-scope", "scope-b", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"other"}',
        ]) == 0
        out_b = json.loads(capsys.readouterr().out)
        assert out_b["pid"] != out1["pid"]

        # 4. `warm status --json` reports both live hosts.
        assert cli.main(["warm", "status", "--json"]) == 0
        status = json.loads(capsys.readouterr().out)
        scopes = {h["scope"]: h for h in status["hosts"]}
        assert scopes["scope-a"]["alive"] is True
        assert scopes["scope-b"]["alive"] is True
        assert scopes["scope-a"]["sessions"] >= 1
    finally:
        # 5. `warm stop --all --json` shuts down every warm host cleanly.
        assert cli.main(["warm", "stop", "--all", "--json"]) == 0
        stopped = json.loads(capsys.readouterr().out)
        assert len(stopped["stopped"]) >= 1

    # Give hosts a moment to release handles, then confirm no live hosts remain.
    time.sleep(0.2)
    assert cli.main(["warm", "status", "--json"]) == 0
    after = json.loads(capsys.readouterr().out)
    assert all(not h["alive"] for h in after["hosts"])


def test_warm_reclaims_stale_handle_and_tools_missing_returns_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A dead warm host's stale handle is reclaimed cleanly on next --warm call."""
    home = tmp_path / "mcp-home"
    home.mkdir()
    monkeypatch.setenv("AGENT_MCP_HOME", str(home))
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1")
    bridge = _write_bridge(tmp_path)

    eff_scope, _ = warm_cli._effective_scope("stale-scope", None)
    sock = warm_cli.warm_socket_path(eff_scope, home)
    sock.parent.mkdir(parents=True, exist_ok=True)
    # Plant a dead loopback endpoint sidecar (Windows) or stale file (POSIX).
    if _HAS_AF_UNIX:
        sock.write_text("stale", encoding="utf-8")
    else:
        _endpoint_path(sock).write_text(
            json.dumps({"port": 1, "token": "dead"}), encoding="utf-8",
        )

    try:
        assert cli.main([
            "call", "--warm", "--warm-scope", "stale-scope", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"recovered"}',
        ]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["args"] == {"tag": "recovered"}

        assert cli.main([
            "tools", "--warm", "--warm-scope", "stale-scope", "--tool", "does-not-exist",
            str(bridge),
        ]) == 1
        assert "not found" in capsys.readouterr().err
    finally:
        cli.main(["warm", "stop", "--all", "--json"])
        capsys.readouterr()


def test_scoped_warm_failure_does_not_fall_back_to_global_serve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When scoped host startup fails, resolve_socket_for_cli must fall back cold."""
    from agent_mcp import ipc as mcp_ipc

    monkeypatch.setattr(warm_cli, "ensure_warm_host", lambda *a, **kw: None)
    monkeypatch.setattr(mcp_ipc, "serve_socket_if_available", lambda: "/tmp/global.sock")
    import argparse

    args = argparse.Namespace(warm=True, warm_scope="isolated", warm_ttl=None, owner_pid=None, no_serve=False)
    sock, skip = warm_cli.resolve_socket_for_cli(args)
    assert sock is None and skip is False


def test_inconclusive_probe_preserves_endpoint_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An inconclusive ping timeout must never unlink an advertised handle."""
    home = tmp_path / "mcp-home"
    home.mkdir()
    eff_scope, _ = warm_cli._effective_scope("busy-scope", None)
    sock = warm_cli.warm_socket_path(eff_scope, home)
    sock.parent.mkdir(parents=True, exist_ok=True)
    handle = sock if _HAS_AF_UNIX else _endpoint_path(sock)
    handle.write_text(json.dumps({"port": 12345, "token": "t"}), encoding="utf-8")

    monkeypatch.setattr(warm_cli, "_probe_warm", lambda *a, **kw: ("inconclusive", None))
    result = warm_cli.ensure_warm_host("busy-scope", home=home)
    assert result is None
    assert handle.exists()


async def test_warmpool_force_closes_transport_when_teardown_hangs() -> None:
    """When __aexit__ hangs mid-pipeline, WarmPool invokes force_close_transport."""
    pool = WarmPool(idle_timeout=0.05, evict_timeout=0.05, close_timeout=0.08)

    class _HungWithForce:
        cfg = parse_config({"server": {"type": "http", "url": "http://127.0.0.1:9"}, "auth": {"kind": "none"}})
        forced = False

        async def __aexit__(self, *_: Any) -> None:
            await asyncio.sleep(60.0)

        async def force_close_transport(self) -> None:
            self.forced = True

    from agent_mcp.warm_pool import _WarmEntry

    sess = _HungWithForce()
    pool._entries["k"] = _WarmEntry(sess)  # type: ignore[arg-type]
    pool._key_locks["k"] = asyncio.Lock()
    await asyncio.wait_for(pool.close_all(), timeout=1.5)
    assert sess.forced is True
    assert pool.size == 0


def test_tools_cold_path_enforces_require_selected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cold `agent-mcp tools --no-serve` refuses a superseded installed slot."""
    from agent_mcp import incoming

    bridge = _write_bridge(tmp_path)

    def _refuse() -> None:
        raise incoming.AdmissionRefused("superseded slot")

    monkeypatch.setattr(incoming, "require_selected", _refuse)
    assert cli.main(["tools", "--no-serve", str(bridge)]) == 1
    assert "superseded slot" in capsys.readouterr().err


def test_effective_scope_binds_caller_cwd_for_installed_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_mcp import incoming

    proj = tmp_path / "project-a"
    proj.mkdir()
    root = tmp_path / "slot-root"
    root.mkdir()
    monkeypatch.setattr(incoming, "launch_generation", lambda: "0.7.0")
    monkeypatch.setattr(incoming, "require_selected", lambda: ("0.7.0", root, root))
    eff, host_cwd = warm_cli._effective_scope("session:1", proj)
    assert Path(host_cwd).resolve() == proj.resolve()
    assert str(proj.resolve()) in eff
    assert "gen:0.7.0" in eff
    assert str(root.resolve()) in eff


async def test_server_close_completes_pool_transport_escalation(tmp_path: Path) -> None:
    """Server._close() must give WarmPool enough budget to run force_close_transport."""
    sock = tmp_path / "serve.sock"
    pool = WarmPool(idle_timeout=60.0, evict_timeout=0.05, close_timeout=0.1)
    server = Server(
        sock, pool=pool, idle_timeout=0, close_grace=0.1,
        enable_lease=False, publish_control=False,
    )

    class _HungEscalate:
        cfg = parse_config({"server": {"type": "http", "url": "http://127.0.0.1:9"}, "auth": {"kind": "none"}})
        forced = False

        async def __aexit__(self, *_: Any) -> None:
            await asyncio.sleep(60.0)

        async def force_close_transport(self) -> None:
            self.forced = True

    from agent_mcp.warm_pool import _WarmEntry

    sess = _HungEscalate()
    pool._entries["k"] = _WarmEntry(sess)  # type: ignore[arg-type]
    pool._key_locks["k"] = asyncio.Lock()

    task = asyncio.create_task(server.serve_forever())
    await _wait_ready(sock)
    server.stop()
    await asyncio.wait_for(task, timeout=3.0)
    assert sess.forced is True
    assert pool.size == 0
    assert serve_socket_if_available(str(sock)) is None


async def test_routed_force_close_bypasses_hung_policy() -> None:
    """OneShotSession.force_close_transport() reaps routed targets even if policy.aclose hangs."""
    from agent_mcp.client import OneShotSession
    from agent_mcp.routing import RoutedCore

    cfg = parse_config({
        "routing": {
            "parameter": "org",
            "catalog": "a",
            "targets": {
                "a": {"server": {"type": "http", "url": "http://127.0.0.1:9"}, "auth": {"kind": "none"}},
            },
        },
    })
    core: Any = RoutedCore(cfg)

    class _HungPolicy:
        async def aclose(self) -> None:
            await asyncio.sleep(60.0)

    class _FakeTargetSession:
        forced = False

        async def force_close_transport(self) -> None:
            self.forced = True

    target_sess = _FakeTargetSession()
    core._policies["a"] = _HungPolicy()
    core._sessions["a"] = target_sess
    session = OneShotSession(cfg)
    session._router = core

    await asyncio.wait_for(session.force_close_transport(), timeout=1.0)
    assert target_sess.forced is True
    assert not core._sessions


def test_probe_warm_treats_timeout_and_permission_causes_as_inconclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_mcp import sockio

    sock = tmp_path / "warm.sock"

    def _timeout_connect(*_a: Any, **_kw: Any) -> Any:
        try:
            raise TimeoutError("timed out")
        except TimeoutError as exc:
            raise sockio.HostUnreachableError("timeout") from exc

    monkeypatch.setattr(sockio, "_connect", _timeout_connect)
    assert warm_cli._probe_warm(sock)[0] == "inconclusive"

    def _refused_connect(*_a: Any, **_kw: Any) -> Any:
        try:
            raise ConnectionRefusedError("refused")
        except ConnectionRefusedError as exc:
            raise sockio.HostUnreachableError("refused") from exc

    monkeypatch.setattr(sockio, "_connect", _refused_connect)
    assert warm_cli._probe_warm(sock)[0] == "dead"


async def test_superseded_host_still_answers_ping_and_shutdown_but_refuses_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After runtime selection changes, old host still probes/shuts down cleanly."""
    from agent_mcp import incoming

    sock = tmp_path / "serve.sock"
    server = Server(sock, idle_timeout=60.0, enable_lease=False, publish_control=False)
    bridge = _write_bridge(tmp_path)
    task = asyncio.create_task(server.serve_forever())
    await _wait_ready(sock)
    try:
        monkeypatch.setattr(incoming, "accepts", lambda _s, _r: False)
        pong = await request_via_socket(sock, {"op": "ping"}, skip_admission=True)
        assert pong and pong["ok"] is True
        refused = await request_via_socket(
            sock, {"op": "call", "bridge": str(bridge), "tool": "t"}, skip_admission=True,
        )
        assert refused and refused["ok"] is False
        assert "generation changed" in refused["error"]
        shut = await request_via_socket(sock, {"op": "shutdown"}, skip_admission=True)
        assert shut and shut["ok"] is True
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        if not task.done():
            server.stop()
            await asyncio.wait_for(task, timeout=2.0)


def test_scoped_execution_context_accepts_http_routed_and_command_auth() -> None:
    from agent_mcp import execution_context

    http_cmd_cfg = parse_config({
        "server": {"type": "http", "url": "https://example.invalid/mcp"},
        "auth": {"kind": "command", "command": ["echo", "tok"], "parse": "raw"},
    })
    key = "ab" * 32
    with pytest.raises(execution_context.SharingUnavailable):
        execution_context._identity(http_cmd_cfg, key, scoped=False)
    digest = execution_context._identity(http_cmd_cfg, key, scoped=True)
    assert len(digest) == 64


def test_warm_stop_reports_failure_and_returns_nonzero_on_inconclusive_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "mcp-home"
    home.mkdir()
    monkeypatch.setenv("AGENT_MCP_HOME", str(home))
    sock = warm_cli.warm_socket_path("stuck-scope", home)
    sock.parent.mkdir(parents=True, exist_ok=True)
    warm_cli._write_meta(sock, {"scope": "stuck-scope", "pid": 99999})
    handle = sock if _HAS_AF_UNIX else _endpoint_path(sock)
    handle.write_text(json.dumps({"port": 12345, "token": "t"}), encoding="utf-8")

    monkeypatch.setattr(warm_cli, "_probe_warm", lambda *a, **kw: ("inconclusive", None))
    rc = cli.main(["warm", "stop", "--scope", "stuck-scope"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "failed to stop: stuck-scope" in out
    assert handle.exists()


def test_warm_status_and_stop_ignore_no_serve_and_skip_empty_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Management commands inspect real handles even with AGENT_MCP_NO_SERVE=1
    and skip stopped scope dirs that only retain warm.log."""
    home = tmp_path / "mcp-home"
    home.mkdir()
    monkeypatch.setenv("AGENT_MCP_HOME", str(home))
    monkeypatch.setenv("AGENT_MCP_NO_SERVE", "1")

    # Already-stopped scope directory with only warm.log is skipped cleanly.
    empty_dir = warm_cli.warm_socket_path("already-stopped", home).parent
    empty_dir.mkdir(parents=True, exist_ok=True)
    (empty_dir / "warm.log").write_text("old log\n", encoding="utf-8")

    assert cli.main(["warm", "stop", "--all", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"stopped": []}

    # A handle present while AGENT_MCP_NO_SERVE=1 is still discovered and probed.
    live_sock = warm_cli.warm_socket_path("live-scope", home)
    live_sock.parent.mkdir(parents=True, exist_ok=True)
    warm_cli._write_meta(live_sock, {"scope": "live-scope", "pid": 4242})
    handle = live_sock if _HAS_AF_UNIX else _endpoint_path(live_sock)
    handle.write_text(json.dumps({"port": 12345, "token": "t"}), encoding="utf-8")

    probed: list[Path] = []

    def _fake_probe(p: Path, **_kw: Any) -> tuple[str, dict[str, Any]]:
        probed.append(p)
        return "alive", {"ok": True, "pid": 4242, "sessions": 1}

    monkeypatch.setattr(warm_cli, "_probe_warm", _fake_probe)
    assert cli.main(["warm", "status", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["hosts"]
    assert len(rows) == 1 and rows[0]["scope"] == "live-scope" and rows[0]["alive"] is True
    assert probed == [live_sock]


async def test_warmpool_close_all_escalates_when_key_lock_is_held() -> None:
    """close_all() must reach force_close_transport even if a stalled call holds key_lock."""
    pool = WarmPool(idle_timeout=60.0, evict_timeout=0.08, close_timeout=0.08)

    class _LockedSession:
        cfg = parse_config({"server": {"type": "http", "url": "http://127.0.0.1:9"}, "auth": {"kind": "none"}})
        forced = False

        async def __aexit__(self, *_: Any) -> None:
            await asyncio.sleep(60.0)

        async def force_close_transport(self) -> None:
            self.forced = True

    from agent_mcp.warm_pool import _WarmEntry

    sess = _LockedSession()
    lock = await pool._key_lock("locked")
    await lock.acquire()
    pool._entries["locked"] = _WarmEntry(sess)  # type: ignore[arg-type]
    try:
        await asyncio.wait_for(pool.close_all(), timeout=1.5)
        assert sess.forced is True
        assert pool.size == 0
    finally:
        lock.release()


async def test_control_drain_counts_in_flight_call_request(tmp_path: Path) -> None:
    """Control-channel drain reports active data-plane calls in busy_sessions."""
    sock = tmp_path / "serve.sock"
    server = Server(
        sock, idle_timeout=60.0, enable_lease=False, publish_control=False,
        control_token="tok",
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    orig_dispatch = server._dispatch

    async def _gated_dispatch(req: dict[str, Any]) -> dict[str, Any]:
        if req.get("op") == "call":
            entered.set()
            await release.wait()
            return {"ok": True, "content": "done", "structured": None, "isError": False}
        return await orig_dispatch(req)

    bridge = _write_bridge(tmp_path)
    server._dispatch = _gated_dispatch  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve_forever())
    await _wait_ready(sock)
    try:
        caller = asyncio.create_task(
            request_via_socket(sock, {"op": "call", "bridge": str(bridge), "tool": "t"}, skip_admission=True)
        )
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        busy_reply = server._control_dispatch({"op": "drain", "token": "tok"})
        assert busy_reply["ok"] is True
        assert busy_reply["busy_sessions"] >= 1
        release.set()
        call_resp = await asyncio.wait_for(caller, timeout=2.0)
        assert call_resp and call_resp["ok"] is True
        idle_reply = server._control_dispatch({"op": "drain", "token": "tok"})
        assert idle_reply["busy_sessions"] == 0
        # New calls arriving after drain begins are refused pre-effect by real _dispatch.
        server._dispatch = orig_dispatch  # type: ignore[method-assign]
        after_drain = await request_via_socket(
            sock, {"op": "call", "bridge": str(bridge), "tool": "t"}, skip_admission=True,
        )
        assert after_drain and after_drain["ok"] is False
        assert after_drain.get("shared_execution") is False
    finally:
        release.set()
        server.stop()
        await asyncio.wait_for(task, timeout=2.0)


async def test_warmpool_close_all_force_closes_opening_session_and_blocks_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """close_all() escalates an in-flight __aenter__() and prevents late publication."""
    pool = WarmPool(idle_timeout=60.0, evict_timeout=0.08, close_timeout=0.08)
    opening = asyncio.Event()
    finish_open = asyncio.Event()

    class _SlowOpeningSession:
        def __init__(self, cfg: Any, injector: Any = None) -> None:
            self.cfg = cfg
            self.injector = injector
            self.forced = False

        async def __aenter__(self) -> _SlowOpeningSession:
            opening.set()
            await finish_open.wait()
            return self

        async def __aexit__(self, *_: Any) -> None:
            pass

        async def force_close_transport(self) -> None:
            self.forced = True

    import agent_mcp.warm_pool as wp

    created: list[_SlowOpeningSession] = []

    def _make_session(cfg: Any, injector: Any = None) -> _SlowOpeningSession:
        sess = _SlowOpeningSession(cfg, injector)
        created.append(sess)
        return sess

    monkeypatch.setattr(wp, "OneShotSession", _make_session)
    cfg = parse_config({"server": {"type": "http", "url": "http://127.0.0.1:9"}, "auth": {"kind": "none"}})
    call_task = asyncio.create_task(pool.call("slow", cfg, "t", {}))
    await asyncio.wait_for(opening.wait(), timeout=2.0)
    await asyncio.wait_for(pool.close_all(), timeout=1.5)
    assert len(created) == 1 and created[0].forced is True
    finish_open.set()
    with pytest.raises(Exception):
        await asyncio.wait_for(call_task, timeout=2.0)
    assert "slow" not in pool._entries


async def test_routed_core_closes_opening_target_and_blocks_late_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RoutedCore closes targets still inside __aenter__() and rejects late publication."""
    from agent_mcp import client as mcp_client
    from agent_mcp.routing import RoutedCore

    cfg = parse_config({
        "routing": {
            "parameter": "org",
            "catalog": "a",
            "targets": {
                "a": {"server": {"type": "http", "url": "http://127.0.0.1:9"}, "auth": {"kind": "none"}},
            },
        },
    })
    core = RoutedCore(cfg)
    opening = asyncio.Event()
    finish_open = asyncio.Event()

    class _OpeningTarget:
        def __init__(self, target_cfg: Any) -> None:
            self.cfg = target_cfg
            self.forced = False

        async def __aenter__(self) -> _OpeningTarget:
            opening.set()
            await finish_open.wait()
            return self

        async def __aexit__(self, *_: Any) -> None:
            pass

        async def force_close_transport(self) -> None:
            self.forced = True

    created: list[_OpeningTarget] = []

    def _make_target(target_cfg: Any) -> _OpeningTarget:
        sess = _OpeningTarget(target_cfg)
        created.append(sess)
        return sess

    monkeypatch.setattr(mcp_client, "OneShotSession", _make_target)
    open_task = asyncio.create_task(core._session("a"))
    await asyncio.wait_for(opening.wait(), timeout=2.0)
    await asyncio.wait_for(core.force_close_transports(), timeout=1.5)
    assert len(created) == 1 and created[0].forced is True
    finish_open.set()
    with pytest.raises(Exception):
        await asyncio.wait_for(open_task, timeout=2.0)
    assert not core._sessions and not core._opening_sessions


def test_standalone_scoped_warm_refuses_sharing_on_credential_env_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Standalone/source scoped warm hosts must qualify execution context and
    refuse sharing when a caller's credential environment changes."""
    home = tmp_path / "mcp-home"
    home.mkdir()
    monkeypatch.setenv("AGENT_MCP_HOME", str(home))
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1")
    monkeypatch.delenv("AGENT_MCP_CALL_WARM", raising=False)
    bridge = _write_bridge(tmp_path)

    try:
        monkeypatch.setenv("AGENT_MCP_TEST_CRED", "alpha")
        assert cli.main([
            "call", "--warm", "--warm-scope", "cred-scope", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"a1"}',
        ]) == 0
        out_a1 = json.loads(capsys.readouterr().out)
        assert out_a1["cred"] == "alpha"

        assert cli.main([
            "call", "--warm", "--warm-scope", "cred-scope", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"a2"}',
        ]) == 0
        out_a2 = json.loads(capsys.readouterr().out)
        assert out_a2["pid"] == out_a1["pid"]
        assert out_a2["cred"] == "alpha"

        # Same scope + bridge with a different credential env must NOT reuse
        # the warm host's upstream identity.
        monkeypatch.setenv("AGENT_MCP_TEST_CRED", "beta")
        assert cli.main([
            "call", "--warm", "--warm-scope", "cred-scope", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"b1"}',
        ]) == 0
        out_b1 = json.loads(capsys.readouterr().out)
        assert out_b1["cred"] == "beta"
        assert out_b1["pid"] != out_a1["pid"]
    finally:
        cli.main(["warm", "stop", "--all", "--json"])
        capsys.readouterr()


async def test_server_close_preserves_live_custody_backend_attachment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ordinary shutdown must treat admitted custody backend handlers as
    attached sessions rather than cancelling them after close_grace."""
    from agent_mcp import backend, custody_contract, execution_context, incoming, ipc
    from agent_mcp.request_context import capture_context

    sock = tmp_path / "serve.sock"
    bridge = _write_bridge(tmp_path)
    server = Server(
        sock, idle_timeout=60.0, close_grace=0.15,
        enable_lease=False, publish_control=False, version="1.0.0",
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    cancelled = False

    class _HoldingBackend:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        async def run(self) -> None:
            nonlocal cancelled
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled = True
                raise

    monkeypatch.setattr(backend, "BackendSession", _HoldingBackend)
    monkeypatch.setattr(incoming, "launch_generation", lambda: "1.0.0")
    monkeypatch.setattr(incoming, "accepts", lambda _s, _r: True)
    monkeypatch.setattr(
        execution_context, "load_config",
        lambda b, _req, loader, *, repository_root, **_kw: loader(b, repository_root=repository_root),
    )

    task = asyncio.create_task(server.serve_forever())
    await _wait_ready(sock)
    reader, writer, token = await ipc._connect(sock)
    try:
        req: dict[str, Any] = {
            "op": "backend",
            "contract": custody_contract.backend_descriptor(),
            "bridge": str(bridge),
            "configuration_context": capture_context(str(bridge)),
            "generation": "1.0.0",
            "runtime_root": str(tmp_path),
            "epoch": 1,
        }
        if token is not None:
            req["token"] = token
        writer.write((json.dumps(req) + "\n").encode("utf-8"))
        await writer.drain()
        ack = json.loads(await asyncio.wait_for(reader.readline(), timeout=2.0))
        assert ack["ok"] is True
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        assert server.attached == 1
        assert len(server._attached_connections) == 1

        server.stop()
        # Wait past close_grace (0.15s); the custody backend must still be live.
        await asyncio.sleep(0.35)
        assert not task.done()
        assert cancelled is False
        assert server.attached == 1

        release.set()
        await asyncio.wait_for(task, timeout=2.0)
        assert cancelled is False
        assert server.attached == 0
        assert not server._attached_connections
    finally:
        release.set()
        await ipc.aclose_writer(writer)
        if not task.done():
            server.stop()
            await asyncio.wait_for(task, timeout=2.0)


async def test_config_replacement_waits_for_healthy_active_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Config replacement must wait for a healthy active routed lease to drain
    naturally instead of force-closing it after evict_timeout."""
    import agent_mcp.warm_pool as wp

    pool = WarmPool(idle_timeout=60.0, evict_timeout=0.08, close_timeout=0.2)
    cfg1 = parse_config({
        "routing": {
            "parameter": "org",
            "catalog": "a",
            "targets": {
                "a": {"server": {"type": "http", "url": "http://127.0.0.1:9"}, "auth": {"kind": "none"}},
            },
        },
    })
    cfg2 = parse_config({
        "routing": {
            "parameter": "org",
            "catalog": "a",
            "targets": {
                "a": {"server": {"type": "http", "url": "http://127.0.0.1:10"}, "auth": {"kind": "none"}},
            },
        },
    })

    in_call = asyncio.Event()
    release_call = asyncio.Event()
    closed_while_active = False

    class _RoutedSession:
        def __init__(self, cfg: Any, injector: Any = None) -> None:
            self.cfg = cfg
            self.injector = injector
            self.active = False
            self.closed = False

        async def __aenter__(self) -> _RoutedSession:
            return self

        async def __aexit__(self, *_: Any) -> None:
            nonlocal closed_while_active
            if self.active:
                closed_while_active = True
            self.closed = True

        async def call_tool(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
            if self.cfg == cfg1:
                self.active = True
                in_call.set()
                try:
                    await release_call.wait()
                finally:
                    self.active = False
            return {"content": [{"type": "text", "text": "ok"}]}

    created: list[_RoutedSession] = []

    def _make_session(cfg: Any, injector: Any = None) -> _RoutedSession:
        sess = _RoutedSession(cfg, injector)
        created.append(sess)
        return sess

    monkeypatch.setattr(wp, "OneShotSession", _make_session)
    call1 = asyncio.create_task(pool.call("r", cfg1, "t", {"org": "a"}))
    await asyncio.wait_for(in_call.wait(), timeout=2.0)

    call2 = asyncio.create_task(pool.call("r", cfg2, "t", {"org": "a"}))
    # Wait past evict_timeout (0.08s); cfg1's active lease must NOT be force-closed.
    await asyncio.sleep(0.25)
    assert not created[0].closed
    assert not call2.done()
    assert closed_while_active is False

    release_call.set()
    await asyncio.wait_for(call1, timeout=2.0)
    await asyncio.wait_for(call2, timeout=2.0)
    assert closed_while_active is False
    assert created[0].closed is True
    assert len(created) == 2


def test_standalone_warm_isolates_cwds_and_releases_worktree_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two standalone directories sharing a scope each get warm reuse, and the
    detached warm host never locks the caller's directory on Windows."""
    import shutil

    home = tmp_path / "mcp-home"
    home.mkdir()
    dir_a = tmp_path / "worktree-a"
    dir_b = tmp_path / "worktree-b"
    dir_a.mkdir()
    dir_b.mkdir()
    monkeypatch.setenv("AGENT_MCP_HOME", str(home))
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1")
    monkeypatch.delenv("AGENT_MCP_CALL_WARM", raising=False)
    bridge = _write_bridge(tmp_path)

    try:
        monkeypatch.chdir(dir_a)
        assert cli.main([
            "call", "--warm", "--warm-scope", "shared", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"a1"}',
        ]) == 0
        out_a1 = json.loads(capsys.readouterr().out)
        assert cli.main([
            "call", "--warm", "--warm-scope", "shared", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"a2"}',
        ]) == 0
        out_a2 = json.loads(capsys.readouterr().out)
        assert out_a1["pid"] == out_a2["pid"]

        # Switch to dir_b with the SAME scope: gets its own warm host and warm reuse.
        monkeypatch.chdir(dir_b)
        assert cli.main([
            "call", "--warm", "--warm-scope", "shared", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"b1"}',
        ]) == 0
        out_b1 = json.loads(capsys.readouterr().out)
        assert cli.main([
            "call", "--warm", "--warm-scope", "shared", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"b2"}',
        ]) == 0
        out_b2 = json.loads(capsys.readouterr().out)
        assert out_b1["pid"] == out_b2["pid"]
        assert out_b1["pid"] != out_a1["pid"]

        # dir_a's warm host is still alive, yet dir_a can be removed cleanly on Windows
        # because the detached host keeps its physical CWD in durable MCP home.
        shutil.rmtree(dir_a)
        assert not dir_a.exists()
    finally:
        monkeypatch.chdir(tmp_path)
        cli.main(["warm", "stop", "--all", "--json"])
        capsys.readouterr()
