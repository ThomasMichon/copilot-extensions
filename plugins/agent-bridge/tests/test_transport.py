"""Tests for transport.py -- SSH spawn and SpawnTarget serialization."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from repository_policy import AgentHostingError

from agent_bridge.connect import ConnectError, ConnectStage
from agent_bridge.transport import (
    _ACP_STDIO_LIMIT_BYTES,
    AgentProcess,
    SpawnTarget,
    _extract_json_object,
    _looks_unprovisioned_project,
    _reresolve_stale_interpreter,
    _resolve_remote_existing_cwd,
    _resolve_worktree,
    _resolve_worktree_remote,
    _wrap_batch_for_windows,
    resolve_local_launch,
    spawn,
    spawn_local,
    spawn_raw,
    spawn_ssh,
)
from agent_bridge.transport import _build_remote_cmd as _guarded_remote_cmd
from agent_bridge.transport import _unguarded_remote_cmd as _build_remote_cmd


@pytest.fixture(autouse=True)
def admitted_transport_target(monkeypatch: pytest.MonkeyPatch) -> None:
    # These units model admitted targets; the repository-hosting suites exercise
    # real admission, including the cold-manager HTTP start regression.
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    monkeypatch.setattr("agent_bridge.hosting_policy.require_path_hosting", lambda *_a, **_k: None)
    monkeypatch.setattr("agent_bridge.transport._build_remote_cmd", _build_remote_cmd)


class TestRemoteCommandAdmission:
    @pytest.mark.parametrize("selection", [{"project": "harness"}, {"cwd": "/workspace"}])
    def test_guarded_command_requires_both_owner_and_exact_path(
        self, selection: dict[str, Any],
    ) -> None:
        with pytest.raises(AgentHostingError, match="exact path and owner"):
            _guarded_remote_cmd(SpawnTarget(type="ssh", host="receiver", **selection))

    def test_guarded_command_checks_policy_before_payload(self) -> None:
        command = _guarded_remote_cmd(SpawnTarget(
            type="ssh", host="receiver", project="harness", cwd="/workspace", explicit_cwd=True,
        ))
        assert command.startswith("harness agent-policy check --path /workspace ")
        assert command.index("agent-policy") < command.index("exec ")


class TestSpawnTargetSerialization:

    def test_roundtrip_local(self) -> None:
        target = SpawnTarget(type="local", cwd="/tmp/test")
        restored = SpawnTarget.from_json(target.to_json())
        assert restored.type == "local"
        assert restored.cwd == "/tmp/test"
        assert restored.host is None

    def test_roundtrip_caller_owner_ref(self) -> None:
        # Ph3c: the caller's qualified ClaimRef survives DB serialization.
        target = SpawnTarget(type="local", cwd="/c",
                             caller_owner_ref="lc/proj/wt-caller")
        restored = SpawnTarget.from_json(target.to_json())
        assert restored.caller_owner_ref == "lc/proj/wt-caller"

    def test_roundtrip_ssh(self) -> None:
        target = SpawnTarget(
            type="ssh",
            cwd="/home/user/src",
            host="server-a",
            user="deploy",
            copilot_path="/usr/local/bin/copilot",
            copilot_args=["--extensions-dir", "/opt/ext"],
            env={"MY_VAR": "hello"},
            project="my-project",
        )
        restored = SpawnTarget.from_json(target.to_json())
        assert restored.type == "ssh"
        assert restored.host == "server-a"
        assert restored.user == "deploy"
        assert restored.copilot_path == "/usr/local/bin/copilot"
        assert restored.copilot_args == ["--extensions-dir", "/opt/ext"]
        assert restored.env == {"MY_VAR": "hello"}
        assert restored.project == "my-project"

    def test_to_json_produces_valid_json(self) -> None:
        target = SpawnTarget(type="ssh", host="test", cwd=".")
        data = json.loads(target.to_json())
        assert data["type"] == "ssh"
        assert data["host"] == "test"

    def test_roundtrip_provider_venue_metadata(self) -> None:
        venue = {
            "schema_version": 1,
            "provider": "agent-containers",
            "target_id": "container:restricted-1",
            "instance_id": "instance-123",
            "workspace_folder": "/workspace/repo",
            "security_profile": "restricted",
            "ready": True,
        }
        target = SpawnTarget(
            type="command",
            spawn_command=["provider", "exec", "restricted-1"],
            venue=venue,
        )
        restored = SpawnTarget.from_json(target.to_json())
        assert restored.venue == venue


class TestBuildRemoteCmd:
    """Tests for _build_remote_cmd -- remote command string construction."""

    def test_project_uses_binstub(self) -> None:
        """With project, should use binstub with --new --no-mux --acp --stdio."""
        target = SpawnTarget(
            type="ssh", host="server-a", user="deploy",
            project="my-project",
            copilot_args=["--allow-all"],
        )
        cmd = _build_remote_cmd(target)
        assert "my-project" in cmd
        assert "--new" in cmd
        assert "--no-mux" in cmd
        assert "--acp" in cmd
        assert "--stdio" in cmd
        # --json forces the binstub's resolve into non-interactive mode so a
        # no-TTY SSH spawn doesn't abort with "no worktree specified".
        assert "--json" in cmd
        assert "--allow-all" in cmd
        # The ACP passthrough separator must be *quoted* so PowerShell (the
        # default OpenSSH shell on native Windows targets) does not strip the
        # bare ``--`` end-of-parameters token (#985).
        assert "'--'" in cmd
        # Should NOT contain cd or export (binstub handles setup)
        assert "cd " not in cmd

    def test_no_project_uses_cd_exec(self) -> None:
        """Without project, should use cd + export + exec copilot."""
        target = SpawnTarget(
            type="ssh", cwd="/home/user/src", host="server-a",
        )
        cmd = _build_remote_cmd(target)
        assert "cd " in cmd
        assert "exec " in cmd
        assert "copilot" in cmd
        assert "--acp" in cmd
        assert "--stdio" in cmd

    def test_env_vars_exported(self) -> None:
        """Without project, should export env vars."""
        target = SpawnTarget(
            type="ssh", cwd=".", host="testhost", user="user",
            env={"FOO": "bar", "BAZ": "qux with spaces"},
        )
        cmd = _build_remote_cmd(target)
        assert "export FOO=" in cmd
        assert "export BAZ=" in cmd

    def test_extra_copilot_args(self) -> None:
        """Extra copilot args should be included in the command."""
        target = SpawnTarget(
            type="ssh", cwd=".", host="testhost",
            copilot_args=["--extensions-dir", "/opt/ext"],
        )
        cmd = _build_remote_cmd(target)
        assert "--extensions-dir" in cmd

    def test_no_project_requires_cwd(self) -> None:
        """Without project and without cwd should raise ValueError."""
        target = SpawnTarget(type="ssh", host="testhost")
        with pytest.raises(ValueError, match="requires 'cwd'"):
            _build_remote_cmd(target)

    def test_custom_copilot_path(self) -> None:
        """Custom copilot_path should be used in the command."""
        target = SpawnTarget(
            type="ssh", cwd=".", host="testhost",
            copilot_path="/usr/local/bin/copilot-beta",
        )
        cmd = _build_remote_cmd(target)
        assert "copilot-beta" in cmd

    def test_project_with_worktree_id_uses_resume(self) -> None:
        """SSH session roll: --worktree-id replaces --new."""
        target = SpawnTarget(
            type="ssh", host="server-a", user="deploy",
            project="my-project",
            worktree_id="anomalous-potato-wsl-20250101-120000-abc1",
        )
        cmd = _build_remote_cmd(target)
        assert "my-project" in cmd
        assert "--worktree-id" in cmd
        assert "anomalous-potato-wsl-20250101-120000-abc1" in cmd
        assert "--no-resume" in cmd
        assert "--new" not in cmd
        assert "--acp" in cmd
        assert "--stdio" in cmd
        # --json forces non-interactive resolve for the resume/session-roll
        # path too (otherwise the no-TTY SSH spawn aborts before Copilot).
        assert "--json" in cmd

    def test_project_pwsh_skips_bash_breadcrumb(self) -> None:
        """PowerShell targets must not get the bash breadcrumb -- it
        ParserErrors in pwsh and aborts the whole launch command (#985).

        The pwsh path is invoked via ``-EncodedCommand`` (quoting-proof,
        DefaultShell-independent) and forced headless with
        ``-WindowStyle Hidden`` so inbound dispatch doesn't pop a console
        window on the target (dotfiles#403).
        """
        import base64

        target = SpawnTarget(
            type="ssh", host="anomalous-potato", user="example-user",
            project="test-chamber", ssh_shell="pwsh",
            copilot_args=["--allow-all"],
        )
        cmd = _build_remote_cmd(target, session_id="s")
        assert "reached-device" not in cmd  # no breadcrumb prelude
        assert not cmd.startswith("(")      # no bash subshell
        assert cmd.startswith("pwsh -NoProfile -WindowStyle Hidden -EncodedCommand ")
        # The encoded payload is the real launch script; decode + assert on it.
        encoded = cmd.rsplit(" ", 1)[-1]
        script = base64.b64decode(encoded).decode("utf-16-le")
        assert script.startswith("test-chamber")
        assert "'--'" in script and "--acp" in script

    def test_project_posix_keeps_breadcrumb(self) -> None:
        """POSIX targets still get the device-arrival breadcrumb."""
        target = SpawnTarget(
            type="ssh", host="h", project="p", ssh_shell="bash",
        )
        cmd = _build_remote_cmd(target, session_id="s")
        assert "reached-device" in cmd


class TestSpawnSsh:
    """Tests for spawn_ssh using ssh-manager's ConnectionManager."""

    @pytest.fixture
    def mock_manager(self) -> MagicMock:
        """Create a mock ConnectionManager."""
        mgr = MagicMock()
        mgr.ensure_connected = AsyncMock()
        mock_proc = MagicMock()
        mock_proc.pid = 99999
        mock_proc.returncode = None
        mgr.open_stdio_channel = AsyncMock(return_value=mock_proc)
        # Remote worktree resolve returns a launch plan with a worktree id.
        plan = {
            "launch": {
                "worktree_id": "server-a-20260101-000000-abcd",
                "work_dir": "/home/deploy/src.worktrees/server-a-20260101-000000-abcd",
            }
        }
        result = MagicMock()
        result.timed_out = False
        result.exit_code = 0
        result.stdout = json.dumps(plan)
        result.stderr = ""
        mgr.exec_command = AsyncMock(return_value=result)
        return mgr

    @pytest.mark.asyncio
    async def test_ssh_uses_connection_manager(self, mock_manager: MagicMock) -> None:
        """spawn_ssh should use ssh-manager's ConnectionManager."""
        target = SpawnTarget(
            type="ssh",
            cwd="/home/deploy/src",
            host="server-a",
            user="deploy",
        )

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            result = await spawn_ssh(target)

        # Verify ensure_connected was called with correct host and source
        mock_manager.ensure_connected.assert_called_once()
        call_args = mock_manager.ensure_connected.call_args
        assert call_args[0][0] == "server-a"  # host
        source = call_args[0][1]
        config = source.get_ssh_config()
        assert config.host_alias == "server-a"
        assert config.user is None

        # Verify open_stdio_channel was called
        mock_manager.open_stdio_channel.assert_called_once()
        channel_args = mock_manager.open_stdio_channel.call_args
        assert channel_args[0][0] == "server-a"  # host
        remote_cmd = channel_args[0][1]
        assert "cd " in remote_cmd
        assert "--acp" in remote_cmd
        assert "--stdio" in remote_cmd

        # Result should be an AgentProcess
        assert isinstance(result, AgentProcess)
        assert result.target == target

    @pytest.mark.asyncio
    async def test_ssh_without_user(self, mock_manager: MagicMock) -> None:
        """SSH target without user should pass None to SSHProfileSource."""
        target = SpawnTarget(type="ssh", cwd=".", host="myhost")

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            await spawn_ssh(target)

        source = mock_manager.ensure_connected.call_args[0][1]
        config = source.get_ssh_config()
        assert config.host_alias == "myhost"
        assert config.user is None

    @pytest.mark.asyncio
    async def test_ssh_with_project(self, mock_manager: MagicMock) -> None:
        """SSH with project should resolve the worktree then resume into it.

        The remote resolve binds worktree_id onto the target, so the launch
        takes _build_remote_cmd's resume branch (--worktree-id) rather than a
        second --new (which would create a duplicate worktree).
        """
        target = SpawnTarget(
            type="ssh", host="server-a", user="deploy",
            project="my-project",
            copilot_args=["--allow-all"],
        )

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            await spawn_ssh(target)

        # Resolve was run over the multiplexed connection.
        mock_manager.exec_command.assert_called_once()
        resolve_cmd = mock_manager.exec_command.call_args[0][1]
        assert "my-project" in resolve_cmd
        assert "resolve" in resolve_cmd
        assert "--json" in resolve_cmd
        assert "--new" in resolve_cmd

        # worktree_id + cwd were bound onto the target for DB persistence.
        assert target.worktree_id == "server-a-20260101-000000-abcd"
        assert target.cwd == (
            "/home/deploy/src.worktrees/server-a-20260101-000000-abcd"
        )

        # The launch resumes the resolved worktree (no second --new create).
        remote_cmd = mock_manager.open_stdio_channel.call_args[0][1]
        assert "my-project" in remote_cmd
        assert "--worktree-id" in remote_cmd
        assert "server-a-20260101-000000-abcd" in remote_cmd
        assert "--no-mux" in remote_cmd
        assert "--acp" in remote_cmd
        assert "--allow-all" in remote_cmd
        # Not the no-project cd-exec fallback (which ends in `&& exec copilot`).
        assert "&& exec " not in remote_cmd

    @pytest.mark.asyncio
    async def test_ssh_project_resolve_failure_fails_closed(self, mock_manager: MagicMock) -> None:
        """If remote resolve fails, the whole connect attempt fails closed.

        A direct launch in an unmanaged, bare-home cwd is never an acceptable
        substitute: it just fails a second time with an unrelated-looking
        error, hiding the real stage-6 cause.
        """
        target = SpawnTarget(
            type="ssh", host="server-a", user="deploy", project="my-project",
        )
        failed = MagicMock()
        failed.timed_out = False
        failed.exit_code = 1
        failed.stdout = ""
        failed.stderr = "resolve blew up"
        mock_manager.exec_command = AsyncMock(return_value=failed)

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            with pytest.raises(ConnectError) as ei:
                await spawn_ssh(target)

        assert ei.value.stage == ConnectStage.WORKTREE
        assert ei.value.retryable is False
        assert "resolve blew up" in str(ei.value)
        # No id bound; the direct launch was never attempted.
        assert target.worktree_id is None
        mock_manager.open_stdio_channel.assert_not_called()

    @pytest.mark.asyncio
    async def test_ssh_unprovisioned_project_fails_loud(self, mock_manager: MagicMock) -> None:
        """#757: an unprovisioned project fails loud, not a degraded launch.

        When the remote resolve is a shell "command not found" for the project
        binstub, spawn_ssh must raise a staged ConnectError(WORKTREE) naming the
        project + host -- and must NOT degrade to a direct --new launch (which
        only surfaces later as a misleading LAUNCH_ACP: Connection closed).
        """
        target = SpawnTarget(
            type="ssh", host="cloud1", user="deploy", project="test-chamber",
            ssh_shell="pwsh",
        )
        notfound = MagicMock()
        notfound.timed_out = False
        notfound.exit_code = 1
        notfound.stdout = ""
        notfound.stderr = (
            "test-chamber: The term 'test-chamber' is not recognized as a "
            "name of a cmdlet, function, script file, or operable program."
        )
        mock_manager.exec_command = AsyncMock(return_value=notfound)

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            with pytest.raises(ConnectError) as ei:
                await spawn_ssh(target)

        err = ei.value
        assert err.stage == ConnectStage.WORKTREE
        assert err.retryable is False
        assert "test-chamber" in err.detail
        assert "cloud1" in err.detail
        assert "not provisioned" in err.detail
        # Crucially: NO degrade -- the direct launch was never attempted.
        mock_manager.open_stdio_channel.assert_not_called()

    @pytest.mark.asyncio
    async def test_ssh_unprovisioned_project_posix_exit_127(self, mock_manager: MagicMock) -> None:
        """POSIX command-not-found (exit 127) is also treated as unprovisioned."""
        target = SpawnTarget(
            type="ssh", host="dev6", user="deploy", project="test-chamber",
            ssh_shell="bash",
        )
        notfound = MagicMock()
        notfound.timed_out = False
        notfound.exit_code = 127
        notfound.stdout = ""
        notfound.stderr = "bash: test-chamber: command not found"
        mock_manager.exec_command = AsyncMock(return_value=notfound)

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            with pytest.raises(ConnectError) as ei:
                await spawn_ssh(target)

        assert ei.value.stage == ConnectStage.WORKTREE
        mock_manager.open_stdio_channel.assert_not_called()

    @pytest.mark.asyncio
    async def test_ssh_generic_resolve_failure_fails_closed(self, mock_manager: MagicMock) -> None:
        """A *generic* resolve failure (not command-not-found) also fails closed.

        Every resolve failure fails the connect attempt -- not only an
        unprovisioned project. A direct launch in an unmanaged (bare-home) cwd
        is never an acceptable substitute: it just fails a second time with an
        unrelated-looking error (an immediate "Connection closed", or an ACP
        handshake timeout), hiding the real stage-6 cause.
        """
        target = SpawnTarget(
            type="ssh", host="server-a", user="deploy", project="my-project",
            ssh_shell="bash",
        )
        failed = MagicMock()
        failed.timed_out = False
        failed.exit_code = 1
        failed.stdout = ""
        failed.stderr = "fatal: some internal resolve error"
        mock_manager.exec_command = AsyncMock(return_value=failed)

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            with pytest.raises(ConnectError) as ei:
                await spawn_ssh(target)

        assert ei.value.stage == ConnectStage.WORKTREE
        assert ei.value.retryable is False
        assert "some internal resolve error" in str(ei.value)
        # Crucially: NO degrade -- the direct launch was never attempted.
        mock_manager.open_stdio_channel.assert_not_called()

    @pytest.mark.asyncio
    async def test_ssh_resolve_success_without_work_dir_fails_closed(
        self, mock_manager: MagicMock,
    ) -> None:
        """A resolve that succeeds but omits work_dir also fails closed.

        Even when the remote resolve command itself reports success, an
        incomplete plan (missing ``work_dir``) must not silently proceed to a
        bare, unmanaged launch.
        """
        target = SpawnTarget(
            type="ssh", host="server-a", user="deploy", project="my-project",
            ssh_shell="bash",
        )
        ok = MagicMock()
        ok.timed_out = False
        ok.exit_code = 0
        ok.stdout = '{"launch": {"worktree_id": "server-a-new-1"}}'
        ok.stderr = ""
        mock_manager.exec_command = AsyncMock(return_value=ok)

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            with pytest.raises(ConnectError) as ei:
                await spawn_ssh(target)

        assert ei.value.stage == ConnectStage.WORKTREE
        assert "incomplete plan" in str(ei.value)
        mock_manager.open_stdio_channel.assert_not_called()

    @pytest.mark.asyncio
    async def test_ssh_resolve_success_without_worktree_id_fails_closed(
        self, mock_manager: MagicMock,
    ) -> None:
        """A resolve that succeeds but omits worktree_id also fails closed.

        An incomplete plan missing ``worktree_id`` must not silently launch
        with ``--new`` (creating a second worktree) using whatever ``cwd`` the
        target happened to already carry.
        """
        target = SpawnTarget(
            type="ssh", host="server-a", user="deploy", project="my-project",
            ssh_shell="bash",
        )
        ok = MagicMock()
        ok.timed_out = False
        ok.exit_code = 0
        ok.stdout = '{"launch": {"work_dir": "/home/deploy/src.worktrees/wt-1"}}'
        ok.stderr = ""
        mock_manager.exec_command = AsyncMock(return_value=ok)

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            with pytest.raises(ConnectError) as ei:
                await spawn_ssh(target)

        assert ei.value.stage == ConnectStage.WORKTREE
        assert "incomplete plan" in str(ei.value)
        mock_manager.open_stdio_channel.assert_not_called()

    @pytest.mark.asyncio
    async def test_ssh_incomplete_plan_fails_closed_despite_preexisting_cwd(
        self, mock_manager: MagicMock,
    ) -> None:
        """A pre-populated ``cwd`` (e.g. a static agent-config ``cwd:``) must
        never substitute for an incomplete resolve plan.

        ``SpawnTarget.cwd`` can be pre-populated from agent config
        (``explicit_cwd`` stays false in that case) -- an incomplete plan
        missing ``worktree_id`` must still fail closed instead of silently
        launching from that unrelated, possibly stale cwd with ``--new``
        (which would also create a second, orphaned worktree).
        """
        target = SpawnTarget(
            type="ssh", host="server-a", user="deploy", project="my-project",
            cwd="/home/deploy/some/other/preconfigured/path", ssh_shell="bash",
        )
        ok = MagicMock()
        ok.timed_out = False
        ok.exit_code = 0
        ok.stdout = "{}"
        ok.stderr = ""
        mock_manager.exec_command = AsyncMock(return_value=ok)

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            with pytest.raises(ConnectError) as ei:
                await spawn_ssh(target)

        assert ei.value.stage == ConnectStage.WORKTREE
        assert "incomplete plan" in str(ei.value)
        mock_manager.open_stdio_channel.assert_not_called()

    @pytest.mark.asyncio
    async def test_ssh_project_with_existing_worktree_id_skips_resolve(
        self, mock_manager: MagicMock,
    ) -> None:
        """A session roll with persisted cwd should not re-resolve."""
        target = SpawnTarget(
            type="ssh", host="server-a", user="deploy", project="my-project",
            cwd="/home/deploy/src.worktrees/server-a-existing-1234",
            worktree_id="server-a-existing-1234",
        )

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            await spawn_ssh(target)

        mock_manager.exec_command.assert_not_called()
        remote_cmd = mock_manager.open_stdio_channel.call_args[0][1]
        assert "--worktree-id" in remote_cmd
        assert "server-a-existing-1234" in remote_cmd

    @pytest.mark.asyncio
    async def test_resolve_remote_existing_cwd_posix(self, mock_manager: MagicMock) -> None:
        """The fallback cwd probe returns the target's existing home directory."""
        result = MagicMock()
        result.timed_out = False
        result.exit_code = 0
        result.stdout = "/home/deploy\n"
        result.stderr = ""
        mock_manager.exec_command = AsyncMock(return_value=result)
        target = SpawnTarget(type="ssh", host="server-a", user="deploy", ssh_shell="bash")

        cwd = await _resolve_remote_existing_cwd(mock_manager, target)

        assert cwd == "/home/deploy"
        cmd = mock_manager.exec_command.call_args[0][1]
        assert "$HOME" in cmd

    @pytest.mark.asyncio
    async def test_ssh_requires_host(self) -> None:
        """SSH spawn without host should raise ValueError."""
        target = SpawnTarget(type="ssh", cwd=".")
        with pytest.raises(ValueError, match="host"):
            await spawn_ssh(target)

    @pytest.mark.asyncio
    async def test_ssh_connection_error_wrapped(self, mock_manager: MagicMock) -> None:
        """ConnectionError from ssh-manager should be wrapped in RuntimeError."""
        target = SpawnTarget(type="ssh", host="badhost", cwd=".")
        mock_manager.ensure_connected = AsyncMock(
            side_effect=ConnectionError("ControlMaster failed")
        )

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            with pytest.raises(RuntimeError, match="Failed to establish SSH"):
                await spawn_ssh(target)

    @pytest.mark.asyncio
    async def test_ssh_connection_reused(self, mock_manager: MagicMock) -> None:
        """Multiple spawns to the same host should call ensure_connected each time."""
        target = SpawnTarget(type="ssh", host="server-a", cwd="/tmp")

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            await spawn_ssh(target)
            await spawn_ssh(target)

        # ensure_connected is idempotent -- called twice but manager handles dedup
        assert mock_manager.ensure_connected.call_count == 2
        assert mock_manager.open_stdio_channel.call_count == 2


class TestLooksUnprovisionedProject:
    """Tests for _looks_unprovisioned_project -- the command-not-found detector."""

    def test_powershell_not_recognized(self) -> None:
        assert _looks_unprovisioned_project(
            "test-chamber",
            "The term 'test-chamber' is not recognized as a name of a cmdlet, "
            "function, script file, or operable program.",
            1,
        )

    def test_cmd_not_recognized(self) -> None:
        assert _looks_unprovisioned_project(
            "test-chamber",
            "'test-chamber' is not recognized as an internal or external command",
            1,
        )

    def test_posix_command_not_found(self) -> None:
        assert _looks_unprovisioned_project(
            "test-chamber", "bash: test-chamber: command not found", 127,
        )

    def test_posix_exit_127_without_name(self) -> None:
        # POSIX 127 is unambiguous command-not-found even if stderr is empty.
        assert _looks_unprovisioned_project("test-chamber", "", 127)

    def test_exit_127_naming_a_different_command_is_not_unprovisioned(self) -> None:
        # A bare 127 whose stderr clearly implicates a *different* missing
        # command (not the project binstub) must not masquerade (review #272).
        assert not _looks_unprovisioned_project(
            "my-project", "bash: git: command not found", 127,
        )

    def test_exit_127_bare_not_found_different_command(self) -> None:
        # dash/ash/busybox report "<cmd>: not found" (no "command"); a different
        # inner command must still not masquerade (review #272 follow-up).
        assert not _looks_unprovisioned_project(
            "my-project", "git: not found", 127,
        )

    def test_exit_127_bare_not_found_project(self) -> None:
        # The project binstub itself reported bare "not found" is unprovisioned.
        assert _looks_unprovisioned_project(
            "test-chamber", "test-chamber: not found", 127,
        )

    def test_generic_failure_is_not_unprovisioned(self) -> None:
        assert not _looks_unprovisioned_project(
            "my-project", "fatal: some internal resolve error", 1,
        )

    def test_inner_command_not_found_does_not_masquerade(self) -> None:
        # A different command missing (not the project binstub) must not match.
        assert not _looks_unprovisioned_project(
            "my-project", "git: command not found", 1,
        )

    def test_missing_project_name_is_safe(self) -> None:
        assert not _looks_unprovisioned_project(
            None, "something is not recognized as a name of a cmdlet", 1,
        )


class TestExtractJsonObject:
    """Tests for _extract_json_object -- tolerant JSON parsing of remote stdout."""

    def test_clean_json(self) -> None:
        assert _extract_json_object('{"a": 1}') == {"a": 1}

    def test_json_with_banner_noise(self) -> None:
        noisy = "Welcome to Ubuntu\nLast login: today\n{\"worktree_id\": \"x\"}\n"
        assert _extract_json_object(noisy) == {"worktree_id": "x"}

    def test_empty_returns_none(self) -> None:
        assert _extract_json_object("") is None
        assert _extract_json_object("   ") is None

    def test_no_object_returns_none(self) -> None:
        assert _extract_json_object("no json here") is None

    def test_non_object_json_returns_none(self) -> None:
        # A bare array is valid JSON but not the object we want.
        assert _extract_json_object("[1, 2, 3]") is None


class TestResolveWorktreeRemote:
    """Tests for _resolve_worktree_remote -- the SSH worktree resolve round-trip."""

    def _ok_result(self, plan: dict[str, Any]) -> MagicMock:
        r = MagicMock()
        r.timed_out = False
        r.exit_code = 0
        r.stdout = json.dumps(plan)
        r.stderr = ""
        return r

    @pytest.mark.asyncio
    async def test_resolve_uses_new_when_no_worktree_id(self) -> None:
        plan = {"launch": {"worktree_id": "wt-1", "work_dir": "/d"}}
        mgr = MagicMock()
        mgr.exec_command = AsyncMock(return_value=self._ok_result(plan))
        target = SpawnTarget(type="ssh", host="h", project="proj")

        out = await _resolve_worktree_remote(mgr, target)

        assert out == plan
        cmd = mgr.exec_command.call_args[0][1]
        assert "proj" in cmd and "resolve" in cmd and "--new" in cmd
        assert "--bridge" in cmd          # bridge-spawned new wt -> kind=bridge
        assert "--worktree-id" not in cmd

    @pytest.mark.asyncio
    async def test_remote_resolve_retries_without_bridge_on_old_remote(self) -> None:
        plan = {"launch": {"worktree_id": "wt-1", "work_dir": "/d"}}
        old = MagicMock()
        old.timed_out = False
        old.exit_code = 2
        old.stdout = ""
        old.stderr = "unrecognized arguments: --bridge"
        mgr = MagicMock()
        mgr.exec_command = AsyncMock(side_effect=[old, self._ok_result(plan)])
        target = SpawnTarget(type="ssh", host="h", project="proj")

        out = await _resolve_worktree_remote(mgr, target)

        assert out == plan
        assert mgr.exec_command.await_count == 2
        first = mgr.exec_command.call_args_list[0][0][1]
        second = mgr.exec_command.call_args_list[1][0][1]
        assert "--bridge" in first
        assert "--bridge" not in second   # retried without the unknown flag

    @pytest.mark.asyncio
    async def test_resolve_uses_worktree_id_when_set(self) -> None:
        plan = {"launch": {"worktree_id": "wt-9", "work_dir": "/d"}}
        mgr = MagicMock()
        mgr.exec_command = AsyncMock(return_value=self._ok_result(plan))
        target = SpawnTarget(type="ssh", host="h", project="proj", worktree_id="wt-9")

        await _resolve_worktree_remote(mgr, target)

        cmd = mgr.exec_command.call_args[0][1]
        assert "--worktree-id" in cmd and "wt-9" in cmd
        assert "--new" not in cmd

    @pytest.mark.asyncio
    async def test_resolve_raises_without_project(self) -> None:
        target = SpawnTarget(type="ssh", host="h")
        with pytest.raises(RuntimeError, match="requires target.project"):
            await _resolve_worktree_remote(MagicMock(), target)

    @pytest.mark.asyncio
    async def test_resolve_raises_on_nonzero_exit(self) -> None:
        r = MagicMock()
        r.timed_out = False
        r.exit_code = 2
        r.stdout = ""
        r.stderr = "boom"
        mgr = MagicMock()
        mgr.exec_command = AsyncMock(return_value=r)
        target = SpawnTarget(type="ssh", host="h", project="proj")
        with pytest.raises(RuntimeError, match="exit 2"):
            await _resolve_worktree_remote(mgr, target)

    @pytest.mark.asyncio
    async def test_resolve_raises_on_timeout(self) -> None:
        r = MagicMock()
        r.timed_out = True
        r.exit_code = -1
        r.stdout = ""
        r.stderr = ""
        mgr = MagicMock()
        mgr.exec_command = AsyncMock(return_value=r)
        target = SpawnTarget(type="ssh", host="h", project="proj")
        with pytest.raises(RuntimeError, match="timed out"):
            await _resolve_worktree_remote(mgr, target)

    @pytest.mark.asyncio
    async def test_resolve_raises_on_unparseable_stdout(self) -> None:
        r = MagicMock()
        r.timed_out = False
        r.exit_code = 0
        r.stdout = "not json at all"
        r.stderr = ""
        mgr = MagicMock()
        mgr.exec_command = AsyncMock(return_value=r)
        target = SpawnTarget(type="ssh", host="h", project="proj")
        with pytest.raises(RuntimeError, match="no JSON object"):
            await _resolve_worktree_remote(mgr, target)


class TestSpawnLocal:
    @pytest.fixture(autouse=True)
    def owner_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("agent_bridge.transport._agent_worktrees_launch_prefix", lambda: ["owner-command"])


    @pytest.mark.asyncio
    @pytest.mark.parametrize("enveloped", [False, True], ids=["direct", "windows-setup"])
    async def test_local_with_project_resolves_then_execs(
        self, enveloped: bool, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Local spawn with project should resolve via --json --new, then exec copilot."""
        target = SpawnTarget(
            type="local",
            project="my-project",
            copilot_args=["--allow-all"],
        )

        # Mock the resolve subprocess (returns JSON plan)
        resolve_proc = MagicMock()
        resolve_proc.returncode = 0
        command = (
            ["pwsh", "-NoProfile", "-File",
             str(Path(__file__).resolve().parents[2] / "agent-worktrees/scripts/default-setup.ps1"),
             "-NativeArgumentsJson", '{"args":[]}']
            if enveloped else ["/usr/bin/copilot"]
        )
        if enveloped:
            monkeypatch.setattr(
                "agent_bridge.local_launch_arguments._worktrees_setup_script",
                lambda: Path(command[3]),
            )
        resolve_plan = {
            "version": 1,
            "worktree": {"id": "test-wt-1234"},
            "launch": {
                "work_dir": "/tmp/worktree",
                "cmd": command,
                "env": {"MY_VAR": "val"},
                "worktree_id": "test-wt-1234",
            },
        }
        resolve_proc.communicate = AsyncMock(
            return_value=(json.dumps(resolve_plan).encode(), b"")
        )

        # Mock the copilot subprocess
        copilot_proc = MagicMock()
        copilot_proc.pid = 12345
        copilot_proc.returncode = None

        with patch("agent_bridge.transport.asyncio") as mock_asyncio, \
             patch("agent_bridge.transport.os.path.exists", return_value=True):
            mock_asyncio.create_subprocess_exec = AsyncMock(
                side_effect=[resolve_proc, copilot_proc]
            )
            mock_asyncio.subprocess = asyncio.subprocess

            result = await spawn_local(target)

            # First call: resolve through the selected owner boundary.
            resolve_call = mock_asyncio.create_subprocess_exec.call_args_list[0]
            resolve_args = resolve_call[0]
            assert resolve_args[0] == "owner-command"
            assert "resolve" in resolve_args
            assert "--json" in resolve_args
            assert "--new" in resolve_args
            assert "--no-resume" in resolve_args

            # Second call: copilot exec
            exec_call = mock_asyncio.create_subprocess_exec.call_args_list[1]
            exec_args = exec_call[0]
            expected_native = ["--acp", "--stdio", "--allow-all"]
            if enveloped:
                assert len(exec_args) == len(command)
                assert Path(exec_args[0]).stem.casefold() == "pwsh"
                assert list(exec_args[1:-1]) == command[1:-1]
                assert json.loads(exec_args[-1]) == {"args": expected_native}
            else:
                assert list(exec_args) == ["/usr/bin/copilot", *expected_native]
            assert exec_call[1]["cwd"] == "/tmp/worktree"
            # The ACP stdout reader must use a large frame limit, not asyncio's
            # 64 KiB default, so large tool results don't drop the connection.
            assert exec_call[1]["limit"] == _ACP_STDIO_LIMIT_BYTES

            assert result.proc == copilot_proc

            # Resolved values should be stored back into target
            assert target.worktree_id == "test-wt-1234"
            assert target.cwd == "/tmp/worktree"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("enveloped", [False, True], ids=["direct", "windows-setup"])
    async def test_local_with_project_resume_worktree(
        self, enveloped: bool, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Local spawn with worktree_id should resolve with --worktree-id."""
        target = SpawnTarget(
            type="local",
            project="my-project",
            worktree_id="existing-wt-5678",
        )

        resolve_proc = MagicMock()
        resolve_proc.returncode = 0
        native = ["--resume", "sess-abc"]
        command = (
            ["powershell", "-NoProfile", "-File",
             str(Path(__file__).resolve().parents[2] / "agent-worktrees/scripts/default-setup.ps1"),
             "-NativeArgumentsJson", json.dumps({"args": native})]
            if enveloped else ["/usr/bin/copilot", *native]
        )
        if enveloped:
            monkeypatch.setattr(
                "agent_bridge.local_launch_arguments._worktrees_setup_script",
                lambda: Path(command[3]),
            )
        resolve_plan = {
            "version": 1,
            "launch": {
                "work_dir": "/tmp/existing",
                "cmd": command,
                "env": {},
                "worktree_id": "existing-wt-5678",
            },
        }
        resolve_proc.communicate = AsyncMock(
            return_value=(json.dumps(resolve_plan).encode(), b"")
        )

        copilot_proc = MagicMock()
        copilot_proc.pid = 12345
        copilot_proc.returncode = None

        with patch("agent_bridge.transport.asyncio") as mock_asyncio, \
             patch("agent_bridge.transport.os.path.exists", return_value=True):
            mock_asyncio.create_subprocess_exec = AsyncMock(
                side_effect=[resolve_proc, copilot_proc]
            )
            mock_asyncio.subprocess = asyncio.subprocess

            await spawn_local(target)

            resolve_args = mock_asyncio.create_subprocess_exec.call_args_list[0][0]
            assert "--worktree-id" in resolve_args
            assert "existing-wt-5678" in resolve_args
            assert "--new" not in resolve_args
            assert "--no-resume" in resolve_args
            exec_call = mock_asyncio.create_subprocess_exec.call_args_list[1]
            exec_args = exec_call[0]
            expected_native = [*native, "--acp", "--stdio"]
            if enveloped:
                assert len(exec_args) == len(command)
                assert Path(exec_args[0]).stem.casefold() == "powershell"
                assert list(exec_args[1:-1]) == command[1:-1]
                assert json.loads(exec_args[-1]) == {"args": expected_native}
            else:
                assert list(exec_args) == ["/usr/bin/copilot", *expected_native]
            assert exec_call[1]["cwd"] == "/tmp/existing"

    @pytest.mark.asyncio
    async def test_local_resolve_failure_raises(self) -> None:
        """Resolve failure should raise RuntimeError."""
        target = SpawnTarget(type="local", project="my-project")

        resolve_proc = MagicMock()
        resolve_proc.returncode = 1
        resolve_proc.communicate = AsyncMock(
            return_value=(b"", b"resolve error details")
        )

        with patch("agent_bridge.transport.asyncio") as mock_asyncio, \
             patch("agent_bridge.transport.os.path.exists", return_value=True):
            mock_asyncio.create_subprocess_exec = AsyncMock(return_value=resolve_proc)
            mock_asyncio.subprocess = asyncio.subprocess

            with pytest.raises(RuntimeError, match="Worktree resolve failed"):
                await spawn_local(target)

    @pytest.mark.asyncio
    async def test_local_without_project_uses_copilot_directly(self) -> None:
        """Local spawn without project should call copilot directly."""
        target = SpawnTarget(type="local", cwd="/tmp/test")

        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.returncode = None

        with patch("agent_bridge.transport.asyncio") as mock_asyncio, \
             patch("agent_bridge.transport._find_copilot", return_value="copilot"), \
             patch("agent_bridge.transport.shutil") as mock_shutil:
            mock_asyncio.create_subprocess_exec = AsyncMock(return_value=mock_proc)
            mock_asyncio.subprocess = asyncio.subprocess
            mock_shutil.which.return_value = None

            await spawn_local(target)

            call_args = mock_asyncio.create_subprocess_exec.call_args
            args = call_args[0]
            assert args[0] == "copilot"


class TestSpawnDispatcher:

    @pytest.mark.asyncio
    async def test_dispatch_local(self) -> None:
        """spawn() dispatches to spawn_local for local targets."""
        target = SpawnTarget(type="local", cwd=".")

        with patch("agent_bridge.transport.spawn_local", new_callable=AsyncMock) as mock_local:
            mock_proc = MagicMock()
            mock_local.return_value = mock_proc

            result = await spawn(target)
            mock_local.assert_called_once()
            assert mock_local.call_args[0][0] == target
            assert result == mock_proc

    @pytest.mark.asyncio
    async def test_dispatch_ssh(self) -> None:
        """spawn() dispatches to spawn_ssh for SSH targets."""
        target = SpawnTarget(type="ssh", cwd=".", host="testhost")

        with patch("agent_bridge.transport.spawn_ssh", new_callable=AsyncMock) as mock_ssh:
            mock_proc = MagicMock()
            mock_ssh.return_value = mock_proc

            result = await spawn(target)
            mock_ssh.assert_called_once()
            assert mock_ssh.call_args[0][0] == target
            assert result == mock_proc


class TestCwdValidation:

    @pytest.mark.asyncio
    async def test_local_without_project_requires_cwd(self) -> None:
        """Local spawn without project and without cwd should raise."""
        target = SpawnTarget(type="local")
        with pytest.raises(ValueError, match="requires 'cwd'"):
            await spawn_local(target)

    @pytest.mark.asyncio
    async def test_ssh_without_project_requires_cwd(self) -> None:
        """SSH spawn without project and without cwd should raise."""
        target = SpawnTarget(type="ssh", host="testhost")

        mock_manager = MagicMock()
        mock_manager.ensure_connected = AsyncMock()
        mock_manager.open_stdio_channel = AsyncMock()

        with patch("agent_bridge.transport.get_default_manager", return_value=mock_manager):
            with pytest.raises(ValueError, match="requires 'cwd'"):
                await spawn_ssh(target)


class TestWrapBatchForWindows:
    """Tests for _wrap_batch_for_windows -- .cmd/.bat wrapping on Windows."""

    def test_wraps_cmd_file_on_windows(self) -> None:
        """A resolved .cmd executable should be wrapped with cmd.exe."""
        args = ["my-project.cmd", "--no-mux", "--acp", "--stdio"]
        env = {"PATH": "C:\\Users\\test\\.local\\bin"}

        with patch("agent_bridge.transport.sys") as mock_sys, \
             patch("agent_bridge.transport.shutil") as mock_shutil:
            mock_sys.platform = "win32"
            mock_shutil.which.return_value = "C:\\Users\\test\\.local\\bin\\my-project.cmd"

            result = _wrap_batch_for_windows(args, env)

        assert result[0].endswith("cmd.exe")
        assert result[1:5] == ["/d", "/v:off", "/s", "/c"]
        assert result[5] == "%COPILOT_VENUE_BATCH_EXECUTABLE%"
        assert env["COPILOT_VENUE_BATCH_EXECUTABLE"] == '"C:\\Users\\test\\.local\\bin\\my-project.cmd"'
        assert "--no-mux" in result
        assert "--acp" in result

    def test_wraps_bat_file_on_windows(self) -> None:
        """.bat files should also be wrapped."""
        args = ["launcher.bat", "--stdio"]
        env: dict[str, str] = {}

        with patch("agent_bridge.transport.sys") as mock_sys, \
             patch("agent_bridge.transport.shutil") as mock_shutil:
            mock_sys.platform = "win32"
            mock_shutil.which.return_value = "C:\\tools\\launcher.bat"

            result = _wrap_batch_for_windows(args, env)

        assert result[0].endswith("cmd.exe")
        assert result[5] == "%COPILOT_VENUE_BATCH_EXECUTABLE%"
        assert env["COPILOT_VENUE_BATCH_EXECUTABLE"] == '"C:\\tools\\launcher.bat"'

    def test_does_not_wrap_exe_on_windows(self) -> None:
        """.exe files should not be wrapped."""
        args = ["copilot.exe", "--acp", "--stdio"]
        env: dict[str, str] = {}

        with patch("agent_bridge.transport.sys") as mock_sys, \
             patch("agent_bridge.transport.shutil") as mock_shutil:
            mock_sys.platform = "win32"
            mock_shutil.which.return_value = "C:\\tools\\copilot.exe"

            result = _wrap_batch_for_windows(args, env)

        assert result[0] == "C:\\tools\\copilot.exe"
        assert "/d" not in result

    def test_noop_on_non_windows(self) -> None:
        """Non-Windows platforms should return args unchanged."""
        args = ["my-project", "--acp", "--stdio"]
        env: dict[str, str] = {}

        with patch("agent_bridge.transport.sys") as mock_sys:
            mock_sys.platform = "linux"

            result = _wrap_batch_for_windows(args, env)

        assert result == args

    def test_which_returns_none_but_literal_is_cmd(self) -> None:
        """If which() fails but the literal arg ends in .cmd, still wrap."""
        args = ["my-project.cmd", "--stdio"]
        env: dict[str, str] = {}

        with patch("agent_bridge.transport.sys") as mock_sys, \
             patch("agent_bridge.transport.shutil") as mock_shutil:
            mock_sys.platform = "win32"
            mock_shutil.which.return_value = None

            result = _wrap_batch_for_windows(args, env)

        assert result[0].endswith("cmd.exe")
        assert result[5] == "%COPILOT_VENUE_BATCH_EXECUTABLE%"
        assert env["COPILOT_VENUE_BATCH_EXECUTABLE"] == '"my-project.cmd"'

    def test_which_resolves_bare_name_to_cmd(self) -> None:
        """A bare project name that resolves to .cmd should be wrapped."""
        args = ["my-control-harness", "--no-mux", "--acp", "--stdio"]
        env = {"PATH": "C:\\Users\\test\\.local\\bin"}

        with patch("agent_bridge.transport.sys") as mock_sys, \
             patch("agent_bridge.transport.shutil") as mock_shutil:
            mock_sys.platform = "win32"
            mock_shutil.which.return_value = "C:\\Users\\test\\.local\\bin\\my-control-harness.cmd"

            result = _wrap_batch_for_windows(args, env)

        assert result[0].endswith("cmd.exe")
        assert result[5] == "%COPILOT_VENUE_BATCH_EXECUTABLE%"
        assert env["COPILOT_VENUE_BATCH_EXECUTABLE"] == '"C:\\Users\\test\\.local\\bin\\my-control-harness.cmd"'
        assert "--no-mux" in result

    def test_uses_comspec_env_var(self) -> None:
        """Should use COMSPEC if set, not hardcoded cmd.exe."""
        args = ["test.cmd"]
        env: dict[str, str] = {}

        with patch("agent_bridge.transport.sys") as mock_sys, \
             patch("agent_bridge.transport.shutil") as mock_shutil, \
             patch.dict("os.environ", {"COMSPEC": "C:\\Windows\\System32\\cmd.exe"}):
            mock_sys.platform = "win32"
            mock_shutil.which.return_value = "test.cmd"

            result = _wrap_batch_for_windows(args, env)

        assert result[0] == "C:\\Windows\\System32\\cmd.exe"

    def test_uses_effective_path_for_resolution(self) -> None:
        """shutil.which should be called with the env's PATH."""
        args = ["my-project"]
        custom_path = "C:\\custom\\bin"
        env = {"PATH": custom_path}

        with patch("agent_bridge.transport.sys") as mock_sys, \
             patch("agent_bridge.transport.shutil") as mock_shutil:
            mock_sys.platform = "win32"
            mock_shutil.which.return_value = None

            _wrap_batch_for_windows(args, env)

        mock_shutil.which.assert_called_once_with("my-project", path=custom_path)


class TestSpawnTargetCommandSerialization:
    """Tests for SpawnTarget with spawn_command field."""

    def test_roundtrip_command(self) -> None:
        target = SpawnTarget(
            type="command",
            spawn_command=["agent-codespaces", "ssh", "--stdio", "my-cs"],
        )
        restored = SpawnTarget.from_json(target.to_json())
        assert restored.type == "command"
        assert restored.spawn_command == [
            "agent-codespaces", "ssh", "--stdio", "my-cs",
        ]

    def test_spawn_command_none_by_default(self) -> None:
        target = SpawnTarget(type="local", cwd="/tmp")
        assert target.spawn_command is None
        data = json.loads(target.to_json())
        assert data["spawn_command"] is None

    def test_roundtrip_preserves_env(self) -> None:
        target = SpawnTarget(
            type="command",
            spawn_command=["echo", "hello"],
            env={"KEY": "value"},
        )
        restored = SpawnTarget.from_json(target.to_json())
        assert restored.env == {"KEY": "value"}


class TestSpawnRaw:
    """Tests for spawn_raw -- raw command spawning."""

    @pytest.mark.asyncio
    async def test_spawn_raw_runs_command(self) -> None:
        target = SpawnTarget(
            type="command",
            spawn_command=["echo", "hello"],
        )
        with patch("agent_bridge.transport.asyncio") as mock_asyncio, \
             patch("agent_bridge.transport._wrap_batch_for_windows") as mock_wrap, \
             patch("agent_bridge.transport._creation_flags", return_value=0):
            mock_proc = MagicMock()
            mock_asyncio.create_subprocess_exec = AsyncMock(return_value=mock_proc)
            mock_asyncio.subprocess = asyncio.subprocess
            mock_wrap.return_value = ["echo", "hello"]

            result = await spawn_raw(target)

            assert result.proc is mock_proc
            mock_asyncio.create_subprocess_exec.assert_called_once()
            call_args = mock_asyncio.create_subprocess_exec.call_args
            assert call_args[0] == ("echo", "hello")
            # ACP stdout reader must use the large frame limit (see spawn_local).
            assert call_args[1]["limit"] == _ACP_STDIO_LIMIT_BYTES

    @pytest.mark.asyncio
    async def test_spawn_raw_requires_spawn_command(self) -> None:
        target = SpawnTarget(type="command")
        with pytest.raises(ValueError, match="spawn_command"):
            await spawn_raw(target)

    @pytest.mark.asyncio
    async def test_spawn_raw_sets_copilot_args_env_for_container_target(self) -> None:
        """A container-backed target's copilot_args (e.g. a charter overlay,
        ``--agent <charter>``) must reach the launched ``agent-containers
        exec`` invocation via the ``AGENT_CONTAINERS_EXEC_COPILOT_ARGS`` env
        var, never trailing argv -- unlike the local/SSH spawn paths, which
        append copilot_args directly onto the launched ``copilot`` command,
        a container target's spawn_command is itself a wrapper binstub that
        can be a Windows ``.cmd`` shim routed through ``cmd.exe``, which
        reparses argv metacharacters but passes the environment through
        untouched."""
        target = SpawnTarget(
            type="command",
            spawn_command=["agent-containers", "exec", "--stdio", "myfleet-1"],
            copilot_args=["--agent", "some-charter"],
            container={"name": "myfleet-1"},
        )
        with patch("agent_bridge.transport.asyncio") as mock_asyncio, \
             patch("agent_bridge.transport._wrap_batch_for_windows") as mock_wrap, \
             patch("agent_bridge.transport._creation_flags", return_value=0):
            mock_proc = MagicMock()
            mock_asyncio.create_subprocess_exec = AsyncMock(return_value=mock_proc)
            mock_asyncio.subprocess = asyncio.subprocess
            mock_wrap.side_effect = lambda cmd, env: cmd

            await spawn_raw(target)

            call_args = mock_asyncio.create_subprocess_exec.call_args
            assert call_args[0] == ("agent-containers", "exec", "--stdio", "myfleet-1")
            assert json.loads(
                call_args[1]["env"]["AGENT_CONTAINERS_EXEC_COPILOT_ARGS"]
            ) == ["--agent", "some-charter"]

    @pytest.mark.asyncio
    async def test_spawn_raw_sets_copilot_args_env_for_restricted_container_target(
        self,
    ) -> None:
        """A restricted-fleet container target carries no ``target.container``
        metadata at all (``ContainerResolver.resolve_spec`` deliberately omits
        it for restricted fleets) -- it is identified only via
        ``venue.provider`` instead, so that must also trigger the env-var
        forwarding, not just ``target.container is not None``."""
        target = SpawnTarget(
            type="command",
            spawn_command=["agent-containers", "exec", "--stdio", "myfleet-1"],
            copilot_args=["--agent", "some-charter"],
            venue={"provider": "agent-containers", "kind": "container"},
        )
        with patch("agent_bridge.transport.asyncio") as mock_asyncio, \
             patch("agent_bridge.transport._wrap_batch_for_windows") as mock_wrap, \
             patch("agent_bridge.transport._creation_flags", return_value=0):
            mock_proc = MagicMock()
            mock_asyncio.create_subprocess_exec = AsyncMock(return_value=mock_proc)
            mock_asyncio.subprocess = asyncio.subprocess
            mock_wrap.side_effect = lambda cmd, env: cmd

            await spawn_raw(target)

            call_args = mock_asyncio.create_subprocess_exec.call_args
            assert json.loads(
                call_args[1]["env"]["AGENT_CONTAINERS_EXEC_COPILOT_ARGS"]
            ) == ["--agent", "some-charter"]

    @pytest.mark.asyncio
    async def test_spawn_raw_does_not_set_copilot_args_env_for_non_container_command(
        self,
    ) -> None:
        """A codespace (or other non-agent-containers) command target's own
        spawn wrapper is not assumed to understand this env var -- it is only
        set for a target carrying agent-containers transport metadata, never
        generically for every command target."""
        target = SpawnTarget(
            type="command",
            spawn_command=["agent-codespaces", "ssh", "--stdio", "my-cs"],
            copilot_args=["--agent", "some-charter"],
        )
        with patch("agent_bridge.transport.asyncio") as mock_asyncio, \
             patch("agent_bridge.transport._wrap_batch_for_windows") as mock_wrap, \
             patch("agent_bridge.transport._creation_flags", return_value=0):
            mock_proc = MagicMock()
            mock_asyncio.create_subprocess_exec = AsyncMock(return_value=mock_proc)
            mock_asyncio.subprocess = asyncio.subprocess
            mock_wrap.side_effect = lambda cmd, env: cmd

            await spawn_raw(target)

            call_args = mock_asyncio.create_subprocess_exec.call_args
            assert call_args[0] == ("agent-codespaces", "ssh", "--stdio", "my-cs")
            assert "AGENT_CONTAINERS_EXEC_COPILOT_ARGS" not in call_args[1]["env"]


class TestSpawnDispatchCommand:
    """Tests for spawn() dispatching to spawn_raw for command targets."""

    @pytest.mark.asyncio
    async def test_spawn_dispatches_command_type(self) -> None:
        target = SpawnTarget(
            type="command",
            spawn_command=["agent-codespaces", "ssh", "--stdio", "my-cs"],
        )
        with patch("agent_bridge.transport.spawn_raw", new_callable=AsyncMock) as mock_raw:
            mock_raw.return_value = MagicMock(spec=AgentProcess)
            await spawn(target)
            mock_raw.assert_called_once()
            assert mock_raw.call_args[0][0] == target

    @pytest.mark.asyncio
    async def test_spawn_dispatches_spawn_command_field(self) -> None:
        """spawn_command field triggers spawn_raw even without type=command."""
        target = SpawnTarget(
            type="local",
            spawn_command=["echo", "hello"],
        )
        with patch("agent_bridge.transport.spawn_raw", new_callable=AsyncMock) as mock_raw:
            mock_raw.return_value = MagicMock(spec=AgentProcess)
            await spawn(target)
            mock_raw.assert_called_once()
            assert mock_raw.call_args[0][0] == target



def _pid_birth(pid: int) -> float | None:
    """Creation time of ``pid`` (an identity check against PID reuse)."""
    import psutil

    try:
        return psutil.Process(pid).create_time()
    except psutil.Error:
        return None


def _pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        waited, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        waited = 0
    return waited == 0


class TestLocalResolveBridgeFallback:
    """The local resolve marks new worktrees kind=bridge, retrying without
    --bridge when the local agent-worktrees runtime is too old for it."""

    @pytest.fixture(autouse=True)
    def owner_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("agent_bridge.transport._agent_worktrees_launch_prefix", lambda: ["owner-command"])

    def _proc(self, returncode: int, stdout: bytes = b"", stderr: bytes = b"") -> MagicMock:
        p = MagicMock()
        p.returncode = returncode
        p.communicate = AsyncMock(return_value=(stdout, stderr))
        return p

    @pytest.mark.asyncio
    @pytest.mark.parametrize("explicit_opt_out", [False, True])
    async def test_explicit_cwd_bypasses_project_worktree_resolution(
        self, tmp_path: Path, explicit_opt_out: bool,
    ) -> None:
        executable = tmp_path / "copilot.exe"
        executable.touch()
        target = SpawnTarget(
            type="local",
            cwd="/tmp/wt-review",
            project="test-chamber",
            worktree_id="wt-review",
            explicit_cwd=True,
            copilot_path=str(executable),
            copilot_args=["--no-auto-update"] if explicit_opt_out else [],
        )

        with patch(
            "agent_bridge.transport._resolve_worktree",
            new=AsyncMock(
                side_effect=AssertionError(
                    "explicit target directory must not create another checkout"
                )
            ),
        ):
            args, cwd, _env = await resolve_local_launch(target)

        assert args == [
            str(executable), "--acp", "--stdio",
            *(["--no-auto-update"] if explicit_opt_out else []),
        ]
        assert cwd == "/tmp/wt-review"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("inherited", "expected"), [(None, "104857600"), ("0", "0")])
    async def test_local_launch_defaults_event_log_rotation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        inherited: str | None, expected: str,
    ) -> None:
        if inherited is None:
            monkeypatch.delenv("COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES", raising=False)
        else:
            monkeypatch.setenv("COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES", inherited)
        executable = tmp_path / "copilot.exe"
        executable.touch()
        target = SpawnTarget(
            type="local", cwd=str(tmp_path), explicit_cwd=True, copilot_path=str(executable),
        )

        _args, _cwd, env = await resolve_local_launch(target)

        assert env["COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES"] == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("inherited", "expected"), [(None, "false"), ("true", "true"), ("", "")])
    async def test_local_launch_disables_tgrep_when_agent_index_active(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        inherited: str | None, expected: str,
    ) -> None:
        copilot_home = tmp_path / "copilot"
        plugin_dir = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-index"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text(
            json.dumps({"name": "agent-index", "version": "0.1.0"}), encoding="utf-8",
        )
        (copilot_home / "settings.json").write_text(
            json.dumps({"enabledPlugins": {"agent-index@copilot-extensions": False}}),
            encoding="utf-8",
        )
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        (copilot_home / "config.json").write_text(
            "// managed header comment\n"
            + json.dumps({"trustedFolders": [str(repo.resolve())]}),
            encoding="utf-8",
        )
        subdir = repo / "nested"
        subdir.mkdir()
        settings = repo / ".github" / "copilot" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(
            json.dumps({"enabledPlugins": {"agent-index@copilot-extensions": True}}),
            encoding="utf-8",
        )
        monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
        if inherited is None:
            monkeypatch.delenv("USE_TGREP", raising=False)
        else:
            monkeypatch.setenv("USE_TGREP", inherited)
        executable = tmp_path / "copilot.exe"
        executable.touch()
        target = SpawnTarget(
            type="local", cwd=str(subdir), explicit_cwd=True, copilot_path=str(executable),
        )

        _args, _cwd, env = await resolve_local_launch(target)

        assert env["USE_TGREP"] == expected

    @pytest.mark.asyncio
    async def test_local_launch_ignores_untrusted_repo_agent_index(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        copilot_home = tmp_path / "copilot"
        plugin_dir = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-index"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text(
            json.dumps({"name": "agent-index", "version": "0.1.0"}), encoding="utf-8",
        )
        (copilot_home / "settings.json").write_text(
            json.dumps({"enabledPlugins": {"agent-index@copilot-extensions": False}}),
            encoding="utf-8",
        )
        (copilot_home / "config.json").write_text(
            json.dumps({"trustedFolders": []}), encoding="utf-8",
        )
        repo = tmp_path / "untrusted-repo"
        (repo / ".git").mkdir(parents=True)
        settings = repo / ".github" / "copilot" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(
            json.dumps({"enabledPlugins": {"agent-index@copilot-extensions": True}}),
            encoding="utf-8",
        )
        monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
        monkeypatch.delenv("USE_TGREP", raising=False)
        executable = tmp_path / "copilot.exe"
        executable.touch()
        target = SpawnTarget(
            type="local", cwd=str(repo), explicit_cwd=True, copilot_path=str(executable),
        )

        _args, _cwd, env = await resolve_local_launch(target)

        assert "USE_TGREP" not in env

        # Untrusted checkouts still honor global activation in the selected Copilot home.
        (copilot_home / "settings.json").write_text(
            json.dumps({"enabledPlugins": {"agent-index@copilot-extensions": True}}),
            encoding="utf-8",
        )
        _args, _cwd, env = await resolve_local_launch(target)
        assert env["USE_TGREP"] == "false"

    @pytest.mark.asyncio
    async def test_local_launch_evaluates_tgrep_after_plugin_preparation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        copilot_home = tmp_path / "copilot"
        copilot_home.mkdir()
        (copilot_home / "settings.json").write_text(
            json.dumps({"enabledPlugins": {"agent-index@copilot-extensions": False}}),
            encoding="utf-8",
        )
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        (copilot_home / "config.json").write_text(
            "// managed header\n" + json.dumps({"trustedFolders": [str(repo.resolve())]}),
            encoding="utf-8",
        )
        prepared_plugin = tmp_path / "prepared-agent-index"
        prepared_plugin.mkdir()
        (prepared_plugin / "plugin.json").write_text(
            json.dumps({"name": "agent-index", "version": "0.1.0"}), encoding="utf-8",
        )
        monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
        monkeypatch.delenv("USE_TGREP", raising=False)
        executable = tmp_path / "copilot.exe"
        executable.touch()
        target = SpawnTarget(
            type="local",
            cwd=str(repo),
            explicit_cwd=True,
            copilot_path=str(executable),
            local_plugin_preparation=True,
            static_plugin_args={"base": [], "automatic": []},
        )

        async def _fake_prepare(
            _target: SpawnTarget, _cwd: str, _env: dict[str, str],
            *, prepared_context: dict[str, Any] | None = None,
        ) -> list[str]:
            if prepared_context is not None:
                prepared_context["applicable"] = True
            return [f"--plugin-dir={prepared_plugin}"]

        with patch("agent_bridge.venue_plugins.prepare_local_plugins", new=_fake_prepare):
            _args, _cwd, env = await resolve_local_launch(target)
        assert env["USE_TGREP"] == "false"

        # Explicit USE_TGREP override is still preserved when preparation loads agent-index.
        target_override = SpawnTarget(
            type="local",
            cwd=str(repo),
            explicit_cwd=True,
            copilot_path=str(executable),
            local_plugin_preparation=True,
            static_plugin_args={"base": [], "automatic": []},
            env={"USE_TGREP": "true"},
        )
        with patch("agent_bridge.venue_plugins.prepare_local_plugins", new=_fake_prepare):
            _args, _cwd, env = await resolve_local_launch(target_override)
        assert env["USE_TGREP"] == "true"

    @pytest.mark.asyncio
    async def test_local_launch_leaves_tgrep_unset_when_agent_index_inactive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        copilot_home = tmp_path / "copilot"
        copilot_home.mkdir()
        (copilot_home / "settings.json").write_text(
            json.dumps({"enabledPlugins": {"agent-index@copilot-extensions": False}}),
            encoding="utf-8",
        )
        monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
        monkeypatch.delenv("USE_TGREP", raising=False)
        executable = tmp_path / "copilot.exe"
        executable.touch()
        target = SpawnTarget(
            type="local", cwd=str(tmp_path), explicit_cwd=True, copilot_path=str(executable),
        )

        _args, _cwd, env = await resolve_local_launch(target)

        assert "USE_TGREP" not in env

    @pytest.mark.asyncio
    async def test_native_resume_without_worktree_reuses_explicit_cwd(self, tmp_path: Path) -> None:
        # A session created in an explicit directory never had a worktree.
        # Resuming it must relaunch in that directory, not `resolve --new`.
        executable = tmp_path / "copilot.exe"
        executable.touch()
        target = SpawnTarget(
            type="local", cwd=str(tmp_path), project="test-chamber",
            explicit_cwd=True, native_resume_id="native-1",
            copilot_path=str(executable),
        )
        with patch(
            "agent_bridge.transport._resolve_worktree",
            new=AsyncMock(side_effect=AssertionError("resume must not create a worktree")),
        ):
            args, cwd, _env = await resolve_local_launch(target)
        assert args[0] == str(executable)
        assert cwd == str(tmp_path)
        assert target.worktree_id is None

    @pytest.mark.asyncio
    async def test_native_resume_of_bound_worktree_uses_owner(self, tmp_path: Path) -> None:
        target = SpawnTarget(
            type="local", cwd=str(tmp_path), project="test-chamber",
            worktree_id="wt-bound", explicit_cwd=True, native_resume_id="native-1",
        )
        plan = {"launch": {"worktree_id": "wt-bound", "work_dir": str(tmp_path), "cmd": ["owner-copilot"]}}
        resolver = AsyncMock(return_value=plan)
        with patch("agent_bridge.transport._resolve_worktree", new=resolver):
            await resolve_local_launch(target)
        resolver.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.skipif(sys.platform != "win32", reason="Windows Job containment")
    async def test_resolver_is_not_run_without_job_containment(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        import agent_procutil

        marker = tmp_path / "ran"
        monkeypatch.setattr(
            "agent_bridge.transport._agent_worktrees_launch_prefix",
            lambda: [sys.executable, "-c", f"import pathlib; pathlib.Path({str(marker)!r}).touch()"],
        )
        monkeypatch.setattr(agent_procutil, "_assign_suspended_to_kill_on_close_job", lambda pid: None)
        spawned: list[Any] = []
        real_exec = asyncio.create_subprocess_exec

        async def capture(*argv: Any, **kw: Any) -> Any:
            proc = await real_exec(*argv, **kw)
            spawned.append(proc)
            return proc

        monkeypatch.setattr("asyncio.create_subprocess_exec", capture)
        target = SpawnTarget(type="local", cwd="/c", project="proj")
        with pytest.raises(RuntimeError, match="containment unavailable"):
            await _resolve_worktree(target, dict(os.environ))
        assert spawned[0].returncode is not None
        await asyncio.sleep(0.5)
        assert not marker.exists()

    @pytest.mark.asyncio
    async def test_finished_resolve_leaves_its_descendants_running(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        # Cleanup containment only applies to an unfinished resolve.
        pid_file = tmp_path / "descendant.pid"
        plan = json.dumps({"launch": {"worktree_id": "wt-1", "work_dir": "/d"}})
        script = (
            "import pathlib, subprocess, sys; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); print({plan!r})"
        )
        monkeypatch.setattr(
            "agent_bridge.transport._agent_worktrees_launch_prefix",
            lambda: [sys.executable, "-c", script],
        )
        target = SpawnTarget(type="local", cwd="/c", project="proj")
        out = await asyncio.wait_for(_resolve_worktree(target, dict(os.environ)), 60)
        assert out["launch"]["worktree_id"] == "wt-1"
        descendant = int(pid_file.read_text())
        born = _pid_birth(descendant)
        try:
            await asyncio.sleep(0.5)
            assert born is not None and _pid_alive(descendant)
        finally:
            # Only kill the exact process this test started (never a reused PID).
            if born is not None and _pid_alive(descendant) and _pid_birth(descendant) == born:
                import psutil

                with contextlib.suppress(psutil.Error):
                    psutil.Process(descendant).kill()

    @pytest.mark.asyncio
    async def test_cancel_after_resolver_exit_kills_surviving_descendant(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        # The resolver exits but a descendant keeps its output pipes open, so
        # communicate() stays pending; cancelling must still kill it.
        pid_file = tmp_path / "descendant.pid"
        script = (
            "import pathlib, subprocess, sys; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
            "stdout=sys.stdout, stderr=sys.stderr, close_fds=False); "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))"
        )
        monkeypatch.setattr(
            "agent_bridge.transport._agent_worktrees_launch_prefix",
            lambda: [sys.executable, "-c", script],
        )
        spawned: list[Any] = []
        real_exec = asyncio.create_subprocess_exec

        async def capture(*argv: Any, **kw: Any) -> Any:
            proc = await real_exec(*argv, **kw)
            if argv and argv[0] == sys.executable:
                spawned.append(proc)
            return proc

        monkeypatch.setattr("asyncio.create_subprocess_exec", capture)
        target = SpawnTarget(type="local", cwd="/c", project="proj")
        task = asyncio.ensure_future(_resolve_worktree(target, dict(os.environ)))
        for _ in range(300):
            if spawned and spawned[0].returncode is not None and pid_file.exists():
                break
            await asyncio.sleep(0.1)
        descendant = int(pid_file.read_text())
        assert spawned[0].returncode is not None and not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(50):
            if not _pid_alive(descendant):
                break
            await asyncio.sleep(0.1)
        assert not _pid_alive(descendant)

    @pytest.mark.asyncio
    async def test_timed_out_resolve_kills_resolver_tree(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        # A caller timeout cancels the resolve; the hung resolver and its
        # descendants (e.g. git) must be killed so retries do not pile up.
        pid_file = tmp_path / "grandchild.pid"
        script = (
            "import pathlib, subprocess, sys, time; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); time.sleep(120)"
        )
        monkeypatch.setattr(
            "agent_bridge.transport._agent_worktrees_launch_prefix",
            lambda: [sys.executable, "-c", script],
        )
        spawned: list[Any] = []
        real_exec = asyncio.create_subprocess_exec

        async def capture(*argv: Any, **kw: Any) -> Any:
            proc = await real_exec(*argv, **kw)
            if argv and argv[0] == sys.executable:
                spawned.append(proc)
            return proc

        monkeypatch.setattr("asyncio.create_subprocess_exec", capture)
        target = SpawnTarget(type="local", cwd="/c", project="proj")
        task = asyncio.ensure_future(_resolve_worktree(target, dict(os.environ)))
        for _ in range(300):
            if pid_file.exists() and pid_file.read_text():
                break
            await asyncio.sleep(0.1)
        grandchild = int(pid_file.read_text())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(spawned) == 1
        assert spawned[0].returncode is not None
        for _ in range(50):
            if not _pid_alive(grandchild):
                break
            await asyncio.sleep(0.1)
        assert not _pid_alive(grandchild)

    @pytest.mark.asyncio
    async def test_local_new_sends_bridge(self) -> None:
        plan = {"launch": {"worktree_id": "wt-1", "work_dir": "/d"}}
        target = SpawnTarget(type="local", cwd="/c", project="proj")
        calls: list[Any] = []

        async def fake_exec(*argv: Any, **kw: Any) -> MagicMock:
            calls.append(argv)
            return self._proc(0, json.dumps(plan).encode())

        with patch("os.path.exists", return_value=True), \
             patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            out = await _resolve_worktree(target, {})

        assert out == plan
        assert "--bridge" in calls[0] and "--new" in calls[0]

    @pytest.mark.asyncio
    async def test_local_retries_without_bridge_on_old_runtime(self) -> None:
        plan = {"launch": {"worktree_id": "wt-1", "work_dir": "/d"}}
        target = SpawnTarget(type="local", cwd="/c", project="proj")
        results = [
            self._proc(2, b"", b"unrecognized arguments: --bridge"),
            self._proc(0, json.dumps(plan).encode()),
        ]
        calls: list[Any] = []

        async def fake_exec(*argv: Any, **kw: Any) -> MagicMock:
            calls.append(argv)
            return results[len(calls) - 1]

        with patch("os.path.exists", return_value=True), \
             patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            out = await _resolve_worktree(target, {})

        assert out == plan
        assert len(calls) == 2
        assert "--bridge" in calls[0]
        assert "--bridge" not in calls[1]

    @pytest.mark.asyncio
    async def test_local_new_sends_caller_worktree(self) -> None:
        # #2178: a caller worktree on the target is recorded on the new worktree.
        plan = {"launch": {"worktree_id": "wt-1", "work_dir": "/d"}}
        target = SpawnTarget(type="local", cwd="/c", project="proj",
                             caller_worktree="lc-win-caller-1")
        calls: list[Any] = []

        async def fake_exec(*argv: Any, **kw: Any) -> MagicMock:
            calls.append(argv)
            return self._proc(0, json.dumps(plan).encode())

        with patch("os.path.exists", return_value=True), \
             patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            out = await _resolve_worktree(target, {})

        assert out == plan
        assert "--caller-worktree" in calls[0]
        assert "lc-win-caller-1" in calls[0]

    @pytest.mark.asyncio
    async def test_local_new_sends_owner_ref(self) -> None:
        # resource-obligation-settlement Ph3c: the caller's qualified ClaimRef is
        # passed as --owner-ref so the bridge worktree records its owner.
        plan = {"launch": {"worktree_id": "wt-1", "work_dir": "/d"}}
        target = SpawnTarget(type="local", cwd="/c", project="proj",
                             caller_owner_ref="lc/proj/wt-caller")
        calls: list[Any] = []

        async def fake_exec(*argv: Any, **kw: Any) -> MagicMock:
            calls.append(argv)
            return self._proc(0, json.dumps(plan).encode())

        with patch("os.path.exists", return_value=True), \
             patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            out = await _resolve_worktree(target, {})

        assert out == plan
        assert "--owner-ref" in calls[0]
        assert "lc/proj/wt-caller" in calls[0]

    @pytest.mark.asyncio
    async def test_local_rejects_when_owner_ref_unknown(self) -> None:
        target = SpawnTarget(type="local", cwd="/c", project="proj",
                             caller_owner_ref="workstation/proj/wt-caller")
        results = [
            self._proc(2, b"", b"unrecognized arguments: --owner-ref"),
        ]
        calls: list[Any] = []

        async def fake_exec(*argv: Any, **kw: Any) -> MagicMock:
            calls.append(argv)
            return results[len(calls) - 1]

        with patch("os.path.exists", return_value=True), \
             patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            with pytest.raises(RuntimeError, match="exit 2.*--owner-ref"):
                await _resolve_worktree(target, {})

        assert len(calls) == 1
        assert "--owner-ref" in calls[0]

    @pytest.mark.asyncio
    async def test_local_rejects_when_caller_flag_unknown(self) -> None:
        target = SpawnTarget(type="local", cwd="/c", project="proj",
                             caller_worktree="wt-caller")
        results = [
            self._proc(2, b"", b"unrecognized arguments: --caller-worktree"),
        ]
        calls: list[Any] = []

        async def fake_exec(*argv: Any, **kw: Any) -> MagicMock:
            calls.append(argv)
            return results[len(calls) - 1]

        with patch("os.path.exists", return_value=True), \
             patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            with pytest.raises(RuntimeError, match="exit 2.*--caller-worktree"):
                await _resolve_worktree(target, {})

        assert len(calls) == 1
        assert "--caller-worktree" in calls[0] and "--bridge" in calls[0]


class TestLocalResolvePassesProject:
    """The local worktree resolve passes the target project as the global
    --project flag -- the ambient $WORKTREE_PROJECT identity fallback was retired
    (cwd-resolution Phase 3), and a bridge resolve runs from a neutral daemon cwd
    outside the repo, so --project is required."""

    @pytest.fixture(autouse=True)
    def owner_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("agent_bridge.transport._agent_worktrees_launch_prefix", lambda: ["owner-command"])

    def _proc(self, returncode: int, stdout: bytes = b"", stderr: bytes = b"") -> MagicMock:
        p = MagicMock()
        p.returncode = returncode
        p.communicate = AsyncMock(return_value=(stdout, stderr))
        return p

    @pytest.mark.asyncio
    async def test_project_flag_precedes_resolve(self) -> None:
        plan = {"launch": {"worktree_id": "wt-1", "work_dir": "/d"}}
        target = SpawnTarget(type="local", cwd="/c", project="test-chamber")
        calls: list[Any] = []

        async def fake_exec(*argv: Any, **kw: Any) -> MagicMock:
            calls.append(list(argv))
            return self._proc(0, json.dumps(plan).encode())

        with patch("os.path.exists", return_value=True), \
             patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            await _resolve_worktree(target, {})

        argv = calls[0]
        assert "--project" in argv
        assert argv[argv.index("--project") + 1] == "test-chamber"
        # global flag comes before the subcommand
        assert argv.index("--project") < argv.index("resolve")

    @pytest.mark.asyncio
    async def test_no_project_flag_when_projectless(self) -> None:
        plan = {"launch": {"worktree_id": "wt-1", "work_dir": "/d"}}
        target = SpawnTarget(type="local", cwd="/c")  # no project -> cwd discovery
        calls: list[Any] = []

        async def fake_exec(*argv: Any, **kw: Any) -> MagicMock:
            calls.append(list(argv))
            return self._proc(0, json.dumps(plan).encode())

        with patch("os.path.exists", return_value=True), \
             patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            await _resolve_worktree(target, {})

        assert "--project" not in calls[0]


class TestReresolveStaleInterpreter:
    """_reresolve_stale_interpreter -- repoint a pruned versioned interpreter."""

    def test_remaps_pruned_version_to_existing_sibling(self, tmp_path: Path) -> None:
        versions = tmp_path / "versions"
        current = versions / "0.4.0-dev62" / "Scripts"
        current.mkdir(parents=True)
        interpreter = current / "python.exe"
        interpreter.write_text("")
        stale = str(versions / "0.4.0-dev39" / "Scripts" / "python.exe")

        out = _reresolve_stale_interpreter([stale, "-m", "agent_codespaces", "ssh"])

        assert out == [str(interpreter), "-m", "agent_codespaces", "ssh"]

    def test_noop_when_interpreter_exists(self, tmp_path: Path) -> None:
        interpreter = tmp_path / "python.exe"
        interpreter.write_text("")
        args = [str(interpreter), "-m", "agent_codespaces"]

        assert _reresolve_stale_interpreter(args) == args

    def test_noop_when_no_version_segment(self, tmp_path: Path) -> None:
        args = [str(tmp_path / "missing.exe"), "-m", "x"]

        assert _reresolve_stale_interpreter(args) == args

    @pytest.mark.parametrize(
        "retired",
        [
            (".install-stage", "20260101T000000-1", "agent-containers"),
            ("snapshots", "0.4.0-dev70"),
        ],
    )
    def test_remaps_removed_payload_copy_to_payload_dir(
        self, tmp_path: Path, retired: tuple[str, ...],
    ) -> None:
        runtime = tmp_path / ".agent-containers"
        stable = tmp_path / "installed" / "agent-containers"
        shim = stable / "bin" / "agent-containers.cmd"
        shim.parent.mkdir(parents=True)
        shim.write_text("")
        runtime.mkdir()
        (runtime / "payload-dir").write_text(f"{stable}\n", encoding="utf-8")
        stale = str(runtime.joinpath(*retired, "bin", "agent-containers.cmd"))

        out = _reresolve_stale_interpreter([stale, "session-host-state", "c1"])

        assert out == [str(shim), "session-host-state", "c1"]

    @pytest.mark.parametrize("pointer", ["staged", "relative", "missing-tail"])
    def test_removed_payload_copy_noop_without_valid_payload_dir(
        self, tmp_path: Path, pointer: str,
    ) -> None:
        runtime = tmp_path / ".agent-containers"
        runtime.mkdir()
        target = {
            "staged": str(runtime / ".install-stage" / "x" / "agent-containers"),
            "relative": "installed/agent-containers",
            "missing-tail": str(tmp_path / "installed" / "agent-containers"),
        }[pointer]
        (runtime / "payload-dir").write_text(target, encoding="utf-8")
        stale = str(
            runtime / ".install-stage" / "20260101T000000-1" / "agent-containers"
            / "bin" / "agent-containers.cmd"
        )
        args = [stale, "session-host-state", "c1"]

        assert _reresolve_stale_interpreter(args) == args

    def test_noop_when_no_sibling_resolves(self, tmp_path: Path) -> None:
        versions = tmp_path / "versions"
        (versions / "0.4.0-dev62").mkdir(parents=True)
        stale = str(versions / "0.4.0-dev39" / "Scripts" / "python.exe")
        args = [stale, "-m", "agent_codespaces"]

        # dev62 dir exists but lacks the Scripts/python.exe tail -> no remap
        assert _reresolve_stale_interpreter(args) == args

    def test_prefers_current_version_marker(self, tmp_path: Path) -> None:
        # Two resolvable slots; the marker names the older one -> marker wins.
        for v in ("0.4.0-dev40", "0.4.0-dev62"):
            scripts = tmp_path / "versions" / v / "Scripts"
            scripts.mkdir(parents=True)
            (scripts / "python.exe").write_text("")
        (tmp_path / "current-version").write_text("0.4.0-dev40\n")
        stale = str(tmp_path / "versions" / "0.4.0-dev39" / "Scripts" / "python.exe")

        out = _reresolve_stale_interpreter([stale, "-m", "x"])

        assert out[0] == str(
            tmp_path / "versions" / "0.4.0-dev40" / "Scripts" / "python.exe"
        )

    def test_natural_order_not_lexicographic(self, tmp_path: Path) -> None:
        # dev9 and dev62 both resolve; no marker -> newest by NUMBER (dev62),
        # not lexicographic ("dev9" > "dev62" as strings).
        for v in ("0.4.0-dev9", "0.4.0-dev62"):
            scripts = tmp_path / "versions" / v / "Scripts"
            scripts.mkdir(parents=True)
            (scripts / "python.exe").write_text("")
        stale = str(tmp_path / "versions" / "0.4.0-dev39" / "Scripts" / "python.exe")

        out = _reresolve_stale_interpreter([stale, "-m", "x"])

        assert out[0] == str(
            tmp_path / "versions" / "0.4.0-dev62" / "Scripts" / "python.exe"
        )

    def test_empty_args(self) -> None:
        assert _reresolve_stale_interpreter([]) == []


class TestAgentProcessKillGracefulWindows:
    """AgentProcess.kill() delegates the Windows tree-kill to the shared
    procgroup.terminate_windows_tree (graceful stdin-close before a forceful
    taskkill -- see #4031); POSIX is unaffected."""

    def _target(self) -> SpawnTarget:
        return SpawnTarget(type="ssh", cwd=".", host="myhost")

    def _fake_proc(self, pid: int = 4242) -> MagicMock:
        proc = MagicMock()
        proc.pid = pid
        proc.returncode = None
        return proc

    @pytest.mark.asyncio
    async def test_delegates_to_windows_helper_on_win32(self) -> None:
        proc = self._fake_proc()
        proc.wait = AsyncMock(return_value=0)
        agent_proc = AgentProcess(proc, self._target())

        with patch("agent_bridge.transport.sys") as mock_sys, \
             patch("agent_bridge.transport.terminate_windows_tree", AsyncMock()) as mock_win:
            mock_sys.platform = "win32"
            await agent_proc.kill()

        mock_win.assert_awaited_once_with(proc)

    @pytest.mark.asyncio
    async def test_posix_unchanged(self) -> None:
        proc = self._fake_proc()
        proc.wait = AsyncMock(return_value=0)
        agent_proc = AgentProcess(proc, self._target())

        with patch("agent_bridge.transport.sys") as mock_sys, \
             patch("agent_bridge.transport.safe_killpg", return_value=True) as mock_killpg, \
             patch("agent_bridge.transport.terminate_windows_tree", AsyncMock()) as mock_win:
            mock_sys.platform = "linux"
            await agent_proc.kill()

        mock_killpg.assert_called_once()
        mock_win.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_noop_when_already_dead(self) -> None:
        proc = self._fake_proc()
        proc.returncode = 0
        agent_proc = AgentProcess(proc, self._target())

        with patch("agent_bridge.transport.terminate_windows_tree", AsyncMock()) as mock_win:
            await agent_proc.kill()

        mock_win.assert_not_awaited()
