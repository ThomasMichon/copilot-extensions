"""Regression tests for core_v2 agent-containers driver-exec launch and subreaper orphan reaping."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import agent_remote_driver
import pytest

from agent_bridge.core_v2.local_driver_transport import LocalDriverVenueTransport
from agent_bridge.core_v2.transport_builder import (
    build_venue_transport,
    supports_core_v2_target,
)
from agent_bridge.transport import SpawnTarget

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("process"),
]

_POLICY_ENV = "AGENT_CONTAINERS_EXEC_REPOSITORY_POLICY_CONTEXT"
_COPILOT_ARGS_ENV = "AGENT_CONTAINERS_EXEC_COPILOT_ARGS"


def _driver_exec_target(
    *,
    portable_policy: Any = ...,
    transport: str = "driver-exec",
    copilot_args: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    venue: dict[str, Any] = {
        "schema_version": 1,
        "provider": "agent-containers",
        "kind": "container",
        "target_id": "container:demo-1",
        "transport": transport,
        "driver": "custom-driver",
    }
    if portable_policy is ...:
        venue["portable_receiving_policy"] = {"version": 1}
    elif portable_policy is not None:
        venue["portable_receiving_policy"] = portable_policy
    return {
        "type": "command",
        "cwd": "/tmp",
        "spawn_command": ["/opt/bin/agent-containers", "exec", "--stdio", "demo-1"],
        "copilot_args": list(copilot_args or []),
        "env": dict(env or {}),
        "venue": venue,
    }


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="core_v2 command targets are Linux-only")
def test_build_venue_transport_forwards_driver_exec_policy_and_copilot_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_bridge.portable_policy.selected_context", lambda: "ctx-live-1")
    meta = {
        "cwd": "/tmp",
        "target": _driver_exec_target(
            copilot_args=["--agent", "worker"],
            env={_POLICY_ENV: "forged-policy", _COPILOT_ARGS_ENV: "not-json"},
        ),
        "copilot_args": ["--model", "m1"],
    }
    transport = build_venue_transport("v2-test-1", meta)
    assert isinstance(transport, LocalDriverVenueTransport)
    assert transport._child_argv == ("/opt/bin/agent-containers", "exec", "--stdio", "demo-1")
    env = transport._subprocess_env()
    assert env[_POLICY_ENV] == "ctx-live-1"
    assert json.loads(env[_COPILOT_ARGS_ENV]) == ["--agent", "worker", "--model", "m1"]
    # Per-launch env= overrides must not replace the generated reserved values.
    overridden = transport._subprocess_env(
        extra={_POLICY_ENV: "forged-override", _COPILOT_ARGS_ENV: '["--evil"]', "SAFE_KEY": "ok"},
    )
    assert overridden[_POLICY_ENV] == "ctx-live-1"
    assert json.loads(overridden[_COPILOT_ARGS_ENV]) == ["--agent", "worker", "--model", "m1"]
    assert overridden["SAFE_KEY"] == "ok"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="core_v2 command targets are Linux-only")
@pytest.mark.asyncio
async def test_cached_transport_reresolves_only_absolute_spawn_command_on_relaunch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_bridge.portable_policy.selected_context", lambda: "ctx-relaunch")
    versions = tmp_path / "versions"
    old_bin = versions / "0.1.0" / "bin" / "python"
    new_bin = versions / "0.2.0" / "bin" / "python"
    old_bin.parent.mkdir(parents=True)
    new_bin.parent.mkdir(parents=True)
    old_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    new_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    (tmp_path / "current-version").write_text("0.1.0\n", encoding="utf-8")

    transport = build_venue_transport(
        "v2-relaunch",
        {
            "cwd": "/tmp",
            "target": {
                **_driver_exec_target(),
                "spawn_command": [str(old_bin), "-m", "agent_containers", "exec", "--stdio", "demo-1"],
            },
        },
    )
    assert isinstance(transport, LocalDriverVenueTransport)
    first_argv, _ = await transport._resolve_launch_inputs(None)
    assert first_argv[0] == str(old_bin)

    # Simulate an upgrade removing the previous versioned slot before a cached-transport relaunch.
    shutil.rmtree(versions / "0.1.0")
    (tmp_path / "current-version").write_text("0.2.0\n", encoding="utf-8")

    probe_calls: list[list[str]] = []
    probe_response: dict[str, Any] = {
        "venue": {
            "target_id": "container:demo-1",
            "driver": "custom-driver",
            "transport": "driver-exec",
            "portable_receiving_policy": {"version": 1},
        },
    }
    probe_rc = 0

    async def _fake_run_provider(
        argv: list[str], *, timeout: int = 70, **_kwargs: Any,
    ) -> tuple[int, bytes, bytes]:
        probe_calls.append(list(argv))
        return probe_rc, json.dumps(probe_response).encode("utf-8"), b""

    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport._run_provider",
        _fake_run_provider,
    )

    second_argv, _ = await transport._resolve_launch_inputs(None)
    assert second_argv == (str(new_bin), "-m", "agent_containers", "exec", "--stdio", "demo-1")
    assert probe_calls == [
        [str(new_bin), "-m", "agent_containers", "namespace-resolve", "demo-1", "--driver-exec-only"],
    ]

    # Pre-v1 replacement omitting portable_receiving_policy must be refused (fail closed).
    probe_response = {
        "venue": {
            "target_id": "container:demo-1",
            "driver": "custom-driver",
            "transport": "driver-exec",
        },
    }
    with pytest.raises(RuntimeError, match="portable receiving policy v1"):
        await transport._resolve_launch_inputs(None)

    # Replacement rejecting --driver-exec-only (older CLI) must also be refused.
    probe_rc = 2
    with pytest.raises(RuntimeError, match="policy verification"):
        await transport._resolve_launch_inputs(None)

    # Explicit missing copilot_path must NOT be substituted with a sibling-slot binary.
    direct_copilot = build_venue_transport(
        "v2-direct-copilot",
        {
            "cwd": "/tmp",
            "target": {
                "type": "local",
                "cwd": "/tmp",
                "copilot_path": str(old_bin),
            },
        },
    )
    assert isinstance(direct_copilot, LocalDriverVenueTransport)
    direct_argv, _ = await direct_copilot._resolve_launch_inputs(None)
    assert direct_argv == (str(old_bin), "--acp")

    # Relative spawn_command must NOT be rewritten against the Bridge working directory.
    monkeypatch.chdir(tmp_path)
    rel_cmd = build_venue_transport(
        "v2-relative-cmd",
        {
            "cwd": "/tmp",
            "target": {
                "type": "command",
                "cwd": "/tmp",
                "spawn_command": ["versions/0.1.0/bin/python", "-m", "agent_containers"],
            },
        },
    )
    assert isinstance(rel_cmd, LocalDriverVenueTransport)
    rel_argv, _ = await rel_cmd._resolve_launch_inputs(None)
    assert rel_argv == ("versions/0.1.0/bin/python", "-m", "agent_containers")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="core_v2 command targets are Linux-only")
def test_build_venue_transport_scrubs_reserved_envs_from_target_overrides_and_ambient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_bridge.portable_policy.selected_context", lambda: "ctx-live-2")
    monkeypatch.setenv(_POLICY_ENV, "ambient-policy")
    monkeypatch.setenv(_COPILOT_ARGS_ENV, '["--ambient"]')

    # No structured copilot_args: spoofed or malformed AGENT_CONTAINERS_EXEC_COPILOT_ARGS
    # in target.env / env_overrides must be stripped before launch.
    no_args = build_venue_transport(
        "v2-test-2a",
        {
            "cwd": "/tmp",
            "target": _driver_exec_target(
                env={_COPILOT_ARGS_ENV: "not-valid-json"},
            ),
            "env_overrides": {_COPILOT_ARGS_ENV: '["--injected"]'},
        },
    )
    assert isinstance(no_args, LocalDriverVenueTransport)
    no_args_env = no_args._subprocess_env()
    assert no_args_env[_POLICY_ENV] == "ctx-live-2"
    assert _COPILOT_ARGS_ENV not in no_args_env

    restricted = build_venue_transport(
        "v2-test-2b",
        {
            "cwd": "/tmp",
            "target": _driver_exec_target(
                portable_policy=None,
                transport="docker",
                copilot_args=["--agent", "restricted-worker"],
                env={_POLICY_ENV: "spoofed"},
            ),
            "env_overrides": {_POLICY_ENV: "override-spoofed"},
        },
    )
    assert isinstance(restricted, LocalDriverVenueTransport)
    assert restricted._child_argv == ("/opt/bin/agent-containers", "exec", "--stdio", "demo-1")
    r_env = restricted._subprocess_env()
    assert _POLICY_ENV not in r_env
    assert json.loads(r_env[_COPILOT_ARGS_ENV]) == ["--agent", "restricted-worker"]

    other = build_venue_transport(
        "v2-test-3",
        {
            "cwd": "/tmp",
            "target": {
                "type": "command",
                "cwd": "/tmp",
                "spawn_command": ["/usr/bin/custom-acp", "--stdio"],
                "copilot_args": ["--flag"],
                "env": {_POLICY_ENV: "spoofed", _COPILOT_ARGS_ENV: '["--spoofed"]'},
            },
        },
    )
    assert isinstance(other, LocalDriverVenueTransport)
    assert other._child_argv == ("/usr/bin/custom-acp", "--stdio", "--flag")
    o_env = other._subprocess_env(
        extra={_POLICY_ENV: "per-launch-forged", _COPILOT_ARGS_ENV: '["--per-launch"]'},
    )
    assert _POLICY_ENV not in o_env
    assert _COPILOT_ARGS_ENV not in o_env


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="core_v2 command targets are Linux-only")
def test_build_venue_transport_rejects_unsupported_driver_exec_policy_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_bridge.portable_policy.selected_context", lambda: "ctx-live-3")
    target = SpawnTarget(
        type="command",
        cwd="/tmp",
        spawn_command=["/opt/bin/agent-containers", "exec", "--stdio", "demo-1"],
        venue={
            "provider": "agent-containers",
            "transport": "driver-exec",
            "portable_receiving_policy": {"version": 99},
        },
    )
    assert supports_core_v2_target(target, platform="linux") is True
    with pytest.raises(RuntimeError, match="Unsupported container portable receiving policy"):
        build_venue_transport(
            "v2-test-4",
            {"cwd": "/tmp", "target": _driver_exec_target(portable_policy={"version": 99})},
        )


_SUBREAPER_NATIVE_CAPTURE_SCRIPT = r"""
import asyncio, json, sys, time
from agent_remote_driver.session_host import host_shutdown

async def main() -> None:
    bash, capture = sys.argv[1], sys.argv[2]
    if not host_shutdown.set_child_subreaper():
        print(json.dumps({"skip": "no child subreaper"}))
        return
    # Keep failure cleanup well within the outer subprocess timeout.
    host_shutdown.SHUTDOWN_DEADLINE_S = 4.0
    script = '. "$1"; capture_native_process 5 /bin/sh -c "printf settled-ok"; rc=$?; printf "%s|%s\\n" "$rc" "$__native_capture_output"'
    t0 = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        bash, "-c", script, "subreaper-capture-check", capture,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def terminate() -> None:
        proc.kill()

    shutdown = host_shutdown.Shutdown(
        proc, stop_accepting=lambda: None, terminate=terminate, drain_complete=None,
    )
    watch = asyncio.create_task(shutdown.watch())
    try:
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=12)
            elapsed = time.monotonic() - t0
        except BaseException:
            await shutdown.run()
            raise
    finally:
        watch.cancel()
        try:
            await watch
        except asyncio.CancelledError:
            pass
    print(json.dumps({
        "rc": proc.returncode,
        "stdout": out_b.decode("utf-8", errors="replace").strip(),
        "stderr": err_b.decode("utf-8", errors="replace").strip(),
        "elapsed": round(elapsed, 3),
        "interval": host_shutdown.ORPHAN_REAP_INTERVAL_S,
    }))

asyncio.run(main())
"""


_IDLE_SCAN_SCRIPT = r"""
import asyncio, json, sys
from agent_remote_driver.session_host import host_shutdown

async def main() -> None:
    if not host_shutdown.set_child_subreaper():
        print(json.dumps({"skip": "no child subreaper"}))
        return
    host_shutdown.SHUTDOWN_DEADLINE_S = 4.0
    list_calls = 0
    real_list = host_shutdown.list_children

    def counted_list():
        nonlocal list_calls
        list_calls += 1
        return real_list()

    host_shutdown.list_children = counted_list
    # Keep a live child running for 1.0s (5 watch ticks at 0.2s) with no exited orphans.
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(1.0)",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    shutdown = host_shutdown.Shutdown(
        proc, stop_accepting=lambda: None, terminate=lambda: asyncio.sleep(0), drain_complete=None,
    )
    watch = asyncio.create_task(shutdown.watch())
    try:
        await asyncio.sleep(0.85)
        idle_scans = list_calls
        rc = await asyncio.wait_for(proc.wait(), timeout=5)
    finally:
        if proc.returncode is None:
            proc.kill()
            await shutdown.run()
        watch.cancel()
        try:
            await watch
        except asyncio.CancelledError:
            pass
    print(json.dumps({"idle_scans": idle_scans, "child_rc": rc}))

asyncio.run(main())
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux subreaper idle scan")
def test_subreaper_watch_skips_child_scans_while_idle_and_preserves_child_status() -> None:
    src = Path(agent_remote_driver.__file__).resolve().parents[1]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [str(src), *filter(None, [os.environ.get("PYTHONPATH")])]
        ),
    }
    result = subprocess.run(
        [sys.executable, "-c", _IDLE_SCAN_SCRIPT],
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
        check=True,
    )
    outcome = json.loads(result.stdout.strip().splitlines()[-1])
    if "skip" in outcome:
        pytest.skip(outcome["skip"])
    assert outcome["idle_scans"] == 0, outcome
    assert outcome["child_rc"] == 0, outcome


@pytest.mark.asyncio
async def test_subreaper_watch_rate_limits_fallback_scans_and_reaps_post_scan_orphan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from agent_remote_driver.session_host import host_shutdown

    # Default fallback cadence must stay well inside native_capture.sh's worst-case
    # 4s integer-second settlement window + two 20ms empty-group checks.
    assert host_shutdown.ORPHAN_REAP_INTERVAL_S < host_shutdown.ORPHAN_REAP_FALLBACK_INTERVAL_S <= 2.0

    monkeypatch.setattr(host_shutdown, "ORPHAN_REAP_INTERVAL_S", 0.01)
    monkeypatch.setattr(host_shutdown, "ORPHAN_REAP_FALLBACK_INTERVAL_S", 0.06)
    monkeypatch.setattr(host_shutdown, "is_child_subreaper", lambda: True)
    monkeypatch.setattr(host_shutdown, "has_exited_child", lambda: None)
    children: set[int] = {4242}
    scans = 0
    reaped: list[int] = []

    def _counted_list() -> set[int]:
        nonlocal scans
        scans += 1
        snap = set(children)
        if scans == 1:
            # Guardian exits immediately after the first fallback scan.
            children.add(7777)
        return snap

    def _reap(pid: int) -> None:
        reaped.append(pid)
        children.discard(pid)

    monkeypatch.setattr(host_shutdown, "list_children", _counted_list)
    monkeypatch.setattr(host_shutdown, "reap_child", _reap)

    class _DummyChild:
        pid: int | None = 4242
        returncode: int | None = None

        async def wait(self) -> int:
            return 0

    async def _noop() -> None:
        return None

    shutdown = host_shutdown.Shutdown(
        _DummyChild(),
        stop_accepting=lambda: None,
        terminate=_noop,
        drain_complete=None,
    )
    watch = asyncio.create_task(shutdown.watch())
    try:
        # After 40ms (3-4 ticks at 10ms), rate limit holds scans to 1 even though orphan 7777 appeared.
        await asyncio.sleep(0.04)
        assert scans == 1
        assert reaped == []
        # By 100ms, the second fallback scan fires and reaps the post-scan orphan 7777.
        await asyncio.sleep(0.06)
    finally:
        watch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watch
    assert scans == 2
    assert reaped == [7777]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux subreaper orphan reaping")
def test_subreaper_watch_reaps_native_capture_guardian_before_settlement_deadline() -> None:
    bash = shutil.which("bash")
    assert bash is not None
    repo_root = Path(__file__).resolve().parents[3]
    capture = repo_root / "libs" / "agent-procutil" / "src" / "agent_procutil" / "native_capture.sh"
    assert capture.is_file()
    src = Path(agent_remote_driver.__file__).resolve().parents[1]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [str(src), *filter(None, [os.environ.get("PYTHONPATH")])]
        ),
    }
    result = subprocess.run(
        [sys.executable, "-c", _SUBREAPER_NATIVE_CAPTURE_SCRIPT, bash, str(capture)],
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
        check=True,
    )
    outcome = json.loads(result.stdout.strip().splitlines()[-1])
    if "skip" in outcome:
        pytest.skip(outcome["skip"])
    assert outcome["rc"] == 0, outcome
    assert outcome["stdout"] == "0|settled-ok", outcome
    assert "group-present-at-cleanup-deadline" not in outcome["stderr"], outcome
    assert outcome["elapsed"] < 3.0, outcome
