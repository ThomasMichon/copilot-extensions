"""The host launch policy, asked before a Session Host is spawned on a CodeSpace."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent_bridge import venue_launch_policy as vlp
from agent_bridge.session_host import codespace_transport
from agent_bridge.session_host.spawner import CodeSpaceSpawner
from agent_bridge.db import Database
from agent_bridge.session_manager import SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


@pytest.fixture(autouse=True)
def _no_host_registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the registration probe at an empty directory (never the real home),
    and the provider registry at an empty one (the PATH stub decides)."""
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_BRIDGE_PROVIDERS_DIR", str(tmp_path / "providers.d"))
    (tmp_path / ".agent-codespaces").mkdir()
    return tmp_path / ".agent-codespaces"


def _check(
    monkeypatch: pytest.MonkeyPatch, *, rc: int = 0, stdout: str = "", stderr: str = "",
    raises: BaseException | None = None, binstub: str | None = "agent-codespaces",
) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if raises:
            raise raises
        return subprocess.CompletedProcess(argv, rc, stdout, stderr)

    monkeypatch.setattr(shutil, "which", lambda _n: binstub)
    monkeypatch.setattr(vlp, "_run_contained", lambda argv, timeout: run(argv))
    return calls


def test_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _check(monkeypatch, rc=0, stdout=json.dumps({"codespace": "cs", "refuse": None}))
    assert vlp.codespace_launch_refusal("cs") is None
    assert [c[:4] for c in calls] == [["agent-codespaces", "launch-check", "cs", "--json"]]
    deadline = float(calls[0][calls[0].index("--deadline") + 1])  # the check answers before the outer kill
    assert 0 < deadline - __import__("time").time() <= vlp._CHECK_TIMEOUT - vlp._CHECK_DEADLINE_MARGIN + 0.01


def test_the_active_provider_manifest_command_is_used_before_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """The daemon's service PATH normally lacks sibling binstubs: providers.d
    carries the active provider's absolute command (in its own install context)."""
    from types import SimpleNamespace as NS

    calls = _check(monkeypatch, rc=0, stdout=json.dumps({"codespace": "cs", "refuse": None}), binstub=None)
    monkeypatch.setattr("agent_bridge.provider_sources.discover_provider_manifests",
                        lambda *a, **k: {"codespace": NS(command=("/opt/cell/bin/agent-codespaces", "--cell"))})
    assert vlp.codespace_launch_refusal("cs") is None
    assert calls[0][:5] == ["/opt/cell/bin/agent-codespaces", "--cell", "launch-check", "cs", "--json"]


def test_refused_carries_the_policy_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    _check(monkeypatch, rc=79, stdout=json.dumps({"codespace": "cs", "refuse": "the operator paused it"}))
    assert vlp.codespace_launch_refusal("cs") == "the operator paused it"
    with pytest.raises(vlp.LaunchRefusedError) as exc:
        vlp.ensure_codespace_launch_allowed("cs")
    assert exc.value.codespace == "cs" and exc.value.reason == "the operator paused it"


@pytest.mark.parametrize("kw", [
    {"binstub": None},  # agent-codespaces absent
    {"rc": 2, "stderr": "argument command: invalid choice: 'launch-check'"},  # too old to check
])
def test_no_check_possible_allows_only_without_a_registration(
    monkeypatch: pytest.MonkeyPatch, _no_host_registration: Path, kw: dict[str, Any],
) -> None:
    _check(monkeypatch, **kw)
    assert vlp.codespace_launch_refusal("cs") is None
    _no_host_registration.mkdir(parents=True, exist_ok=True)
    (_no_host_registration / "launch-policy.json").write_text('{"argv": ["x"]}', encoding="utf-8")
    reason = vlp.codespace_launch_refusal("cs")
    assert reason and "registered but can't be checked" in reason


def test_a_cell_runtime_home_never_hides_the_machine_wide_registration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _no_host_registration: Path,
) -> None:
    """One registration gates every launch on the machine: an installation
    cell's own AGENT_CODESPACES_HOME doesn't move where it is looked for."""
    _check(monkeypatch, binstub=None)
    monkeypatch.setenv("AGENT_CODESPACES_HOME", str(tmp_path / "cell-7"))
    (_no_host_registration / "launch-policy.json").write_text('{"argv": ["x"]}', encoding="utf-8")
    reason = vlp.codespace_launch_refusal("cs")
    assert reason and "registered but can't be checked" in reason


def test_a_registration_probe_error_is_treated_as_registered(
    monkeypatch: pytest.MonkeyPatch, _no_host_registration: Path,
) -> None:
    """Only a definite FileNotFoundError may allow an unchecked launch."""
    _check(monkeypatch, binstub=None)
    real_lstat = os.lstat

    def lstat(path: Any, *a: Any, **k: Any) -> os.stat_result:
        if str(path).endswith("launch-policy.json"):
            raise PermissionError("no traverse permission")
        return real_lstat(path, *a, **k)

    monkeypatch.setattr(os, "lstat", lstat)
    reason = vlp.codespace_launch_refusal("cs")
    assert reason and "registered but can't be checked" in reason


@pytest.mark.parametrize("kw,needle", [
    ({"rc": 1, "stderr": "Traceback ..."}, "exit 1"),
    ({"rc": 78, "stderr": "[BLOCKED] context refused"}, "exit 78"),
    ({"raises": subprocess.TimeoutExpired(["x"], 60)}, "timed out"),
    ({"raises": OSError("permission denied")}, "could not run"),
    ({"rc": 0, "stdout": ""}, "without an explicit allow"),
    ({"rc": 0, "stdout": '{"codespace": "cs", "ref'}, "without an explicit allow"),
    ({"rc": 0, "stdout": '{"codespace": "cs"}'}, "without an explicit allow"),
    ({"rc": 0, "stdout": '{"codespace": "cs", "refuse": "paused"}'}, "without an explicit allow"),
])
def test_a_check_that_cannot_answer_fails_closed(monkeypatch: pytest.MonkeyPatch, kw: dict[str, Any], needle: str) -> None:
    _check(monkeypatch, **kw)
    reason = vlp.codespace_launch_refusal("cs")
    assert reason and needle in reason


@pytest.mark.asyncio
async def test_the_spawner_asks_before_launching_and_never_launches_when_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launched: list[list[str]] = []

    async def spawn(self: CodeSpaceSpawner, child_argv: list[str], **kwargs: Any) -> Any:
        launched.append(child_argv)
        return "host"

    monkeypatch.setattr(CodeSpaceSpawner, "spawn", spawn)
    spawner = codespace_transport.build_codespace_spawner("cs")
    assert isinstance(spawner, CodeSpaceSpawner)

    _check(monkeypatch, rc=79, stdout=json.dumps({"refuse": "paused"}))
    with pytest.raises(vlp.LaunchRefusedError):
        await spawner.spawn(["copilot"], session_id="s1")
    assert launched == []

    _check(monkeypatch, rc=0, stdout=json.dumps({"refuse": None}))
    spawned: Any = await spawner.spawn(["copilot"], session_id="s1")
    assert spawned == "host"
    assert launched == [["copilot"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_recreate", [False, True])  # True: the implicit resume a send triggers
async def test_a_refused_resume_is_terminal_never_retried_or_recreated(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch, allow_recreate: bool,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from agent_bridge.session_manager import Session

    target = SpawnTarget(
        type="command", spawn_command=["agent-codespaces", "ssh", "cs-one", "--stdio"],
        codespace={"name": "cs-one", "repo": "org/repo",
                   "acp_command": "cd /workspaces/repo && copilot --acp --stdio",
                   "workspace_folder": "/workspaces/repo"},
    )
    session = Session("s1", "one", target, "codespace:cs-one")
    session.acp_session_id = "acp-1"
    session.status = SessionStatus.STOPPED
    session.event_log = MagicMock()
    session_manager._sessions["s1"] = session
    monkeypatch.setattr(session_manager, "_try_reattach_live_host", AsyncMock(return_value=False))
    host_resume = AsyncMock(side_effect=vlp.LaunchRefusedError("cs-one", "the operator paused it"))
    monkeypatch.setattr(session_manager, "_resume_via_new_remote_host", host_resume)
    from agent_bridge.hosted_transport_launch import HostedLaunchCustody

    monkeypatch.setattr(HostedLaunchCustody, "spawn",
                        AsyncMock(side_effect=AssertionError("a refusal must not fall back to a fresh launch")))

    with pytest.raises(vlp.LaunchRefusedError):
        await session_manager.resume_session("s1", allow_recreate=allow_recreate)

    host_resume.assert_awaited_once()  # asked once, not once per ladder round
    assert session.status is SessionStatus.STOPPED
    events = [c.args[0] for c in session.event_log.append.call_args_list]
    assert "launch_refused" in events and "acp_resume_retry" not in events
    # The durable stop that `wait --attention stopped` settles on.
    assert ("session_state_changed", {"status": "stopped", "reason": "launch_refused"}) in [
        c.args for c in session.event_log.append.call_args_list]


@pytest.mark.asyncio
@pytest.mark.usefixtures("permitted_provider_hosting")
async def test_a_refused_resync_records_the_refusal_and_the_durable_stop(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from agent_bridge.session_manager import Session

    target = SpawnTarget(type="command", spawn_command=["agent-codespaces", "ssh", "cs-one", "--stdio"],
                         codespace={"name": "cs-one", "repo": "org/repo"})
    session = Session("s1", "one", target, "codespace:cs-one")
    session.acp_session_id = "acp-1"
    session.status = SessionStatus.IDLE
    session.event_log = MagicMock()
    session_manager._sessions["s1"] = session
    session_manager.db.create_session(
        "s1", "one", "codespace:cs-one", "/workspace", "command", "idle", 1.0,
        acp_session_id="acp-1", target_json=target.to_json(),
    )
    from agent_bridge.hosted_transport_launch import HostedLaunchCustody

    monkeypatch.setattr(vlp, "codespace_launch_refusal", lambda name: "paused")
    monkeypatch.setattr(HostedLaunchCustody, "spawn",
                        AsyncMock(side_effect=AssertionError("must not launch a Host")))
    with pytest.raises(vlp.LaunchRefusedError):
        await session_manager.resync_session("s1")
    calls = [c.args for c in session.event_log.append.call_args_list]
    assert ("launch_refused", {"codespace": "cs-one", "reason": "paused"}) in calls
    assert ("session_state_changed", {"status": "stopped", "reason": "launch_refused"}) in calls
    assert session.status is SessionStatus.STOPPED


@pytest.mark.asyncio
async def test_a_refusal_at_the_final_recreate_still_records_the_typed_event(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The policy can change to refused after the ladder's ordinary failures: the
    recreate step's refusal gets the same launch_refused event, not just an error."""
    from unittest.mock import AsyncMock, MagicMock

    from agent_bridge.session_manager import Session

    target = SpawnTarget(
        type="command", spawn_command=["agent-codespaces", "ssh", "cs-one", "--stdio"],
        codespace={"name": "cs-one", "repo": "org/repo",
                   "acp_command": "cd /workspaces/repo && copilot --acp --stdio",
                   "workspace_folder": "/workspaces/repo"},
    )
    session = Session("s1", "one", target, "codespace:cs-one")
    session.acp_session_id = "acp-1"
    session.status = SessionStatus.STOPPED
    session.event_log = MagicMock()
    session_manager._sessions["s1"] = session
    monkeypatch.setattr(session_manager, "_try_reattach_live_host", AsyncMock(return_value=False))

    async def host(_session: Any, *, load_existing: bool = True, **_kw: Any) -> None:
        if load_existing:
            raise RuntimeError("wedged")  # an ordinary ladder failure, retried
        raise vlp.LaunchRefusedError("cs-one", "paused meanwhile")

    monkeypatch.setattr(session_manager, "_resume_via_new_remote_host", host)
    monkeypatch.setattr("agent_bridge.session_resume.asyncio.sleep", AsyncMock())
    with pytest.raises(vlp.LaunchRefusedError):
        await session_manager.resume_session("s1", allow_recreate=True)
    events = [c.args[0] for c in session.event_log.append.call_args_list]
    assert "acp_resume_retry" in events and "launch_refused" in events
    assert session.status is SessionStatus.STOPPED


@pytest.mark.asyncio
async def test_a_refused_start_fails_the_session_with_a_typed_event(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, permitted_provider_hosting: AsyncMock,
) -> None:
    monkeypatch.setattr("agent_bridge.session_host.codespace_transport.build_codespace_spawner",
                        lambda *a, **k: SimpleNamespace(transport=SimpleNamespace(
                            run=AsyncMock(return_value=(0, "/workspaces/example\n", "")),
                        )))
    monkeypatch.setattr("agent_bridge.venue_plugins.prepare_venue_plugins", AsyncMock(return_value=[]))
    monkeypatch.setattr("agent_bridge.session_manager._claim_codespace", lambda *a, **k: ("ok", ""))
    monkeypatch.setattr("agent_bridge.session_manager._resolve_relay_launch_env", lambda *a: ("", None))
    release = Mock(return_value=True)
    monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", release)

    async def refused_connect(self: SessionManager, target: SpawnTarget, **kwargs: Any) -> None:
        raise vlp.LaunchRefusedError("example-codespace", "the operator paused it")

    monkeypatch.setattr(SessionManager, "_connect_via_session_host", refused_connect)
    target = SpawnTarget(
        type="command", cwd="/workspaces/example", caller_worktree=str(tmp_db.db_path.parent),
        codespace={"name": "example-codespace", "repo": "example/repo",
                   "acp_command": "cd /workspaces/example && copilot --acp --stdio",
                   "workspace_folder": "/workspaces/example"},
    )
    manager = SessionManager(tmp_db)
    session = await manager.start_session(target, agent_name="codespace:example")
    assert session.status == SessionStatus.FAILED
    assert session.event_log is not None
    events = {e.event: e.data for e in session.event_log.get_events()}
    assert events["launch_refused"] == {"codespace": "example-codespace", "reason": "the operator paused it"}
    release.assert_called_once_with("example-codespace", str(tmp_db.db_path.parent))
    assert not manager._codespace_lock_sessions


def test_the_contained_check_decodes_leniently() -> None:
    """Malformed bytes must reach the answer validation (and refuse), never raise
    UnicodeDecodeError out of the gate."""
    import sys

    done = vlp._run_contained([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff{x')"], 20)
    assert done.returncode == 0 and done.stdout.startswith("\ufffd")


def test_a_check_timeout_kills_its_whole_tree() -> None:
    """The provider command is a runtime gate that can start children: a
    grandchild holding the pipes must not keep the launch waiting."""
    import sys
    import time

    grandchild = "import time; time.sleep(30)"
    code = (f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {grandchild!r}]); "
            "time.sleep(30)")
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        vlp._run_contained([sys.executable, "-c", code], 1.0)
    assert time.monotonic() - started < 15

@pytest.mark.asyncio
async def test_a_raw_codespace_spawn_asks_the_policy_too(
    monkeypatch: pytest.MonkeyPatch, permitted_provider_hosting: AsyncMock,
) -> None:
    """A resync (or a resume without a Session Host) spawns through the raw
    transport: it must not launch a worker the host policy refuses."""
    from agent_bridge import transport

    monkeypatch.setattr(vlp, "codespace_launch_refusal", lambda name: f"{name} is paused")
    monkeypatch.setattr(transport, "spawn_raw", AsyncMock(side_effect=AssertionError("must not launch")))
    target = SpawnTarget(type="command", spawn_command=["agent-codespaces", "ssh", "cs-one", "--stdio"],
                         codespace={"name": "cs-one", "repo": "org/repo"})
    with pytest.raises(vlp.LaunchRefusedError) as exc:
        await transport.spawn(target)
    assert exc.value.codespace == "cs-one"


@pytest.mark.asyncio
async def test_a_legacy_codespace_target_is_gated_by_its_command(
    monkeypatch: pytest.MonkeyPatch, permitted_provider_hosting: AsyncMock,
) -> None:
    """A target persisted before the codespace block existed names its CodeSpace
    only in its ``agent-codespaces ... --stdio`` command; a resync of it is
    gated like any other."""
    from agent_bridge import transport

    monkeypatch.setattr(vlp, "codespace_launch_refusal", lambda name: f"{name} is paused")
    monkeypatch.setattr(transport, "spawn_raw", AsyncMock(side_effect=AssertionError("must not launch")))
    target = SpawnTarget(type="command", codespace=None,
                         spawn_command=["agent-codespaces", "ssh", "--stdio", "cs-legacy", "--repo", "org/repo",
                                        "--remote-cmd", "copilot --acp"])
    with pytest.raises(vlp.LaunchRefusedError) as exc:
        await transport.spawn(target)
    assert exc.value.codespace == "cs-legacy"
