"""Tests for per-target SSH serialization in the ssh CLI (#20)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from agent_codespaces import __main__ as cli
from agent_codespaces.__main__ import _BUSY_EXIT, _COORDINATION_EXIT, main
from agent_codespaces.resolver import _build_spawn_command


class TestSpawnCommandForce:
    def test_bridge_spawn_uses_force(self):
        cmd = _build_spawn_command("cs-alpha", "copilot --acp --stdio")
        assert "--force" in cmd
        # --force must precede the --remote-cmd-file payload so it is parsed as
        # a flag, not swallowed into the remote command reference.
        assert cmd.index("--force") < cmd.index("--remote-cmd-file")
        assert "--stdio" in cmd


def _spawn_sleeper() -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.2)
    return proc


class TestSshBusyRejection:
    def test_busy_target_rejected(self, tmp_path, monkeypatch, capsys):
        locks = tmp_path / "locks"
        locks.mkdir(parents=True)
        monkeypatch.setattr("ssh_manager.locks.locks_dir", lambda: locks)
        monkeypatch.setattr(
            "agent_codespaces.__main__.load_merged_config",
            lambda: SimpleNamespace(
                credentials=SimpleNamespace(relay_port=9857)
            ),
        )

        from ssh_manager.locks import LockHolder, TargetLock

        # Pre-write a lock held by a *different* live process so acquire is not
        # treated as re-entrant for this test process.
        sleeper = _spawn_sleeper()
        try:
            pre = TargetLock("cs-busy", directory=locks)
            holder = LockHolder(
                pid=sleeper.pid, op="stdio", target="cs-busy",
                started_at=time.time(),
            )
            pre.path.write_text(json.dumps(holder.__dict__), encoding="utf-8")

            rc = main(["ssh", "cs-busy", "--no-relay"])
            assert rc == _BUSY_EXIT
            err = capsys.readouterr().err
            assert "BUSY" in err
            assert str(sleeper.pid) in err
            # The lock file must still belong to the incumbent (not stolen).
            assert pre.read_holder().pid == sleeper.pid
        finally:
            sleeper.terminate()
            sleeper.wait(timeout=5)

    @pytest.mark.parametrize(
        "payload",
        [
            {"pid": 424242, "op": "session-host", "target": "cs-protected", "started_at": 100.0},
            {"pid": 424242, "target": "cs-protected", "started_at": 100.0},
        ],
    )
    def test_ssh_force_refuses_protected_or_ambiguous_lock_holder(
        self, tmp_path, monkeypatch, capsys, payload,
    ):
        import ssh_manager.locks as locks_mod

        locks = tmp_path / "locks"
        locks.mkdir(parents=True)
        monkeypatch.setattr("ssh_manager.locks.locks_dir", lambda: locks)
        monkeypatch.setattr(
            "agent_codespaces.__main__.load_merged_config",
            lambda: SimpleNamespace(
                credentials=SimpleNamespace(relay_port=9857),
                repos={},
            ),
        )
        monkeypatch.setattr(locks_mod, "pid_alive", lambda pid: pid == 424242)
        terminated: list[int] = []
        monkeypatch.setattr(locks_mod, "_terminate", lambda pid, **_kw: terminated.append(pid))

        lock_path = locks / "cs-protected.lock"
        raw = json.dumps(payload)
        lock_path.write_text(raw, encoding="utf-8")

        rc = main(["ssh", "cs-protected", "--force", "--no-relay"])
        assert rc == _BUSY_EXIT
        assert terminated == []
        assert lock_path.read_text(encoding="utf-8") == raw
        err = capsys.readouterr().err
        assert "Refusing to evict" in err
        assert "re-run with --force" not in err

    def test_stale_lock_does_not_block(self, tmp_path, monkeypatch):
        """A lock from a dead pid must not wedge the target.

        We can't drive a real SSH here, so assert acquire() reclaims a stale
        lock rather than raising busy.
        """
        locks = tmp_path / "locks"
        locks.mkdir(parents=True)
        from ssh_manager.locks import LockHolder, TargetBusyError, TargetLock

        lock = TargetLock("cs-stale", directory=locks)
        dead = LockHolder(
            pid=2**31 - 1, op="stdio", target="cs-stale", started_at=time.time()
        )
        lock.path.write_text(json.dumps(dead.__dict__), encoding="utf-8")
        try:
            lock.acquire()  # must not raise
            assert lock.read_holder().pid == os.getpid()
        except TargetBusyError:  # pragma: no cover
            raise AssertionError("stale lock should be reclaimed, not busy")
        finally:
            lock.release()


class _FakeCommandResult:
    stdout = "ok"
    stderr = ""
    exit_code = 0
    timed_out = False


class _FakeManager:
    def __init__(self, calls: list[str], *, hang_connect: bool = False) -> None:
        self.calls = calls
        self.hang_connect = hang_connect
        self.port_forwards: list[list[str]] = []

    async def ensure_connected(self, *_args, **_kwargs):
        self.calls.append("ensure_connected")
        if len(_args) >= 3:
            self.port_forwards.append(list(_args[2]))
        if self.hang_connect:
            import asyncio

            await asyncio.sleep(30)
        return SimpleNamespace(config=SimpleNamespace(ssh_target="cs-one"))

    async def exec_command(self, *_args, **_kwargs):
        if "/dev/tcp/127.0.0.1/" in _args[1]:
            self.calls.append("relay_probe")
            return SimpleNamespace(
                stdout="OK\n", stderr="", exit_code=0, timed_out=False,
            )
        if "agent-policy check" in _args[1]:
            self.calls.append("hosting")
            return SimpleNamespace(
                stdout=json.dumps({
                    "version": 1, "allowed": True, "repository": "/workspaces/product",
                    "expose_agent": None, "sources": [], "denied_by": [],
                }),
                stderr="", exit_code=0, timed_out=False,
            )
        self.calls.append("exec_command")
        return _FakeCommandResult()

    async def open_stdio_channel(self, *_args, **_kwargs):
        self.calls.append("open_stdio_channel")
        return SimpleNamespace(returncode=0)

    async def disconnect(self, *_args, **_kwargs):
        self.calls.append("disconnect")


class _FailingExecManager:
    async def exec_command(self, *_args, **_kwargs):
        raise RuntimeError("network down")


def _fake_config():
    return SimpleNamespace(
        credentials=SimpleNamespace(relay_port=9857),
        dotfiles_repo="example/dotfiles",
        harness_repo="example/harness",
        repos={},
        resolved_workspace_folder_for=lambda _repo: "/workspaces/product",
        source_paths=[],
        codespace_plugins=[],
        provision_for_repo=lambda _repo: SimpleNamespace(
            global_on_connect=[],
            global_on_create=[],
            repos={},
        ),
    )


def _patch_ssh_dependencies(monkeypatch, tmp_path, manager):
    locks = tmp_path / "locks"
    locks.mkdir(parents=True)

    class _FakeRelayForward:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    monkeypatch.setattr("ssh_manager.locks.locks_dir", lambda: locks)
    monkeypatch.setattr("ssh_manager.ConnectionManager", lambda: manager)
    monkeypatch.setattr("ssh_manager.SupervisedRelayForward", _FakeRelayForward)
    monkeypatch.setattr(
        "agent_codespaces.lifecycle.account_for_codespace",
        lambda _name: None,
    )
    monkeypatch.setattr(cli, "load_merged_config", _fake_config)
    monkeypatch.setattr("agent_codespaces.config.load_merged_config", _fake_config)
    monkeypatch.setattr(cli, "_lookup_codespace_repo", lambda _name: "example/product")
    monkeypatch.setattr(
        "agent_codespaces.lifecycle.list_codespaces",
        lambda: [SimpleNamespace(
            name="cs-dispatch", display_name="cs-dispatch", repository="example/product",
            state="Available", account="",
        )],
    )
    monkeypatch.setattr(cli, "_clear_status_quietly", lambda _name: None)
    monkeypatch.setattr(cli, "_relay_listening", lambda _port: True)
    monkeypatch.setattr("agent_codespaces.relay_token.token_for", lambda _name, **kw: "tok")
    return locks


class TestDiagnosticRemoteCmd:
    def test_stdio_missing_receiver_refuses_final_launch_when_preparation_skipped(
        self, tmp_path, monkeypatch, capsys,
    ):
        from unittest.mock import AsyncMock

        calls: list[str] = []

        class MissingReceiver(_FakeManager):
            async def exec_command(self, _name, command, **_kwargs):
                if "agent-policy check" in command:
                    calls.append("missing-receiver")
                    return SimpleNamespace(
                        exit_code=127, stdout="__HOSTING_RECEIVER_ABSENT__\n",
                        stderr="", timed_out=False,
                    )
                if "python3 -I -S -c" in command:
                    calls.append("provisionless-preflight")
                    return SimpleNamespace(
                        exit_code=0, stderr="", timed_out=False,
                        stdout=json.dumps({
                            "version": 1, "allowed": True,
                            "repository": "/workspaces/product",
                            "expose_agent": None, "sources": [], "denied_by": [],
                        }),
                    )
                return await super().exec_command(_name, command, **_kwargs)

        manager = MissingReceiver(calls)
        _patch_ssh_dependencies(monkeypatch, tmp_path, manager)
        platform = AsyncMock()
        monkeypatch.setattr(cli, "_preflight_copilot_platform", platform)
        monkeypatch.setattr(cli, "_pipe_stdio", AsyncMock())

        rc = main([
            "ssh", "cs-dispatch", "--stdio", "--no-relay", "--no-provision",
            "--remote-cmd", "copilot --acp",
        ])

        assert rc != 0
        assert "receiver unsupported" in capsys.readouterr().err
        assert calls.count("provisionless-preflight") == 1
        assert "open_stdio_channel" not in calls
        platform.assert_not_awaited()

    def test_skips_heavy_provisioning_by_default_and_emits_progress(
        self, tmp_path, monkeypatch, capsys
    ):
        calls: list[str] = []
        manager = _FakeManager(calls)
        _patch_ssh_dependencies(monkeypatch, tmp_path, manager)

        async def record(name):
            calls.append(name)

        monkeypatch.setattr(cli, "_provision_relay_helpers", lambda *_a: record("relay"))
        monkeypatch.setattr(cli, "_verify_remote_auth", lambda *_a, **_kw: record("auth"))
        monkeypatch.setattr(
            cli, "_provision_dotfiles", lambda *_a, **_kw: record("dotfiles")
        )
        monkeypatch.setattr(cli, "_provision_harness", lambda *_a, **_kw: record("harness"))
        monkeypatch.setattr(
            cli, "_register_codespace_plugins", lambda *_a: record("register")
        )
        monkeypatch.setattr(cli, "_provision_repo_hooks", lambda *_a, **_kw: record("hooks"))
        monkeypatch.setattr(cli, "_stage_plugins", lambda *_a: record("stage"))
        monkeypatch.setattr(cli, "_warm_remote_auth_cache", lambda *_a, **_kw: record("warm"))

        rc = main(["ssh", "cs-diag", "--remote-cmd", "echo ok", "--timeout", "5"])

        assert rc == 0
        assert "relay" in calls
        assert "auth" in calls
        assert "exec_command" in calls
        assert manager.port_forwards == [[]]
        assert "dotfiles" not in calls
        assert "harness" not in calls
        assert "register" not in calls
        assert "hooks" not in calls
        assert "stage" not in calls
        assert "warm" not in calls
        err = capsys.readouterr().err
        assert "[stage 3/ssh-to-target] started" in err
        assert "heavy provisioning skipped" in err
        assert "[stage 7/launch-acp] started: remote command" in err

    def test_auth_cache_warmup_runs_for_stdio_dispatch(
        self, tmp_path, monkeypatch
    ):
        calls: list[str] = []
        hook_environment = []
        manager = _FakeManager(calls)
        _patch_ssh_dependencies(monkeypatch, tmp_path, manager)

        async def record(name):
            calls.append(name)

        async def empty_list(*_a, **_kw):
            calls.append("register")
            return []

        async def hooks(*_a, **kwargs):
            hook_environment.append(kwargs["relay_env"])
            calls.append("hooks")

        monkeypatch.setattr(cli, "_provision_relay_helpers", lambda *_a: record("relay"))
        monkeypatch.setattr(cli, "_verify_remote_auth", lambda *_a, **_kw: record("auth"))
        monkeypatch.setattr(cli, "_provision_dotfiles", lambda *_a, **_kw: record("dotfiles"))
        monkeypatch.setattr(cli, "_provision_harness", lambda *_a, **_kw: record("harness"))
        monkeypatch.setattr(cli, "_register_codespace_plugins", empty_list)
        monkeypatch.setattr(cli, "_provision_repo_hooks", hooks)
        monkeypatch.setattr(cli, "_stage_plugins", empty_list)
        monkeypatch.setattr(cli, "_warm_remote_auth_cache", lambda *_a, **_kw: record("warm"))
        monkeypatch.setattr(cli, "_pipe_stdio", lambda *_a: record("pipe"))

        rc = main([
            "ssh",
            "cs-dispatch",
            "--stdio",
            "--remote-cmd",
            "copilot --acp --stdio",
        ])

        assert rc == 0
        assert "warm" in calls
        assert len(hook_environment) == 1
        assert "LC_GIT_CREDENTIAL_RELAY" in hook_environment[0]
        assert calls.index("hosting") < calls.index("relay") < calls.index("hooks")
        assert calls.index("hooks") < calls.index("register") < calls.index("open_stdio_channel")
        assert calls.index("auth") < calls.index("warm") < calls.index("open_stdio_channel")


class TestAuthCacheWarmup:
    @pytest.mark.asyncio
    async def test_warmup_is_best_effort(self):
        await cli._warm_remote_auth_cache(
            _FailingExecManager(),
            "cs-offline",
            _fake_config(),
            relay_env="export LC_GIT_CREDENTIAL_RELAY=9857;",
        )

    @pytest.mark.asyncio
    async def test_warmup_uses_ado_helper_for_scoped_and_bare_tokens(self):
        commands: list[str] = []

        class CapturingManager:
            async def exec_command(self, _name, command, **_kwargs):
                commands.append(command)
                return _FakeCommandResult()

        await cli._warm_remote_auth_cache(
            CapturingManager(),
            "cs-auth",
            _fake_config(),
            relay_env="export LC_GIT_CREDENTIAL_RELAY=9857;",
        )

        warmup = commands[-1]
        assert "azure-auth-helper" not in warmup
        assert (
            "ado-auth-helper get-access-token "
            "--resource 499b84ac-1321-427f-aa17-267ca6975798"
        ) in warmup
        assert "ado-auth-helper get-access-token >/dev/null" in warmup

    def test_auth_cache_warmup_can_be_requested_for_diagnostic_remote_cmd(
        self, tmp_path, monkeypatch
    ):
        calls: list[str] = []
        manager = _FakeManager(calls)
        _patch_ssh_dependencies(monkeypatch, tmp_path, manager)

        async def record(name):
            calls.append(name)

        monkeypatch.setattr(cli, "_provision_relay_helpers", lambda *_a: record("relay"))
        monkeypatch.setattr(cli, "_verify_remote_auth", lambda *_a, **_kw: record("auth"))
        monkeypatch.setattr(cli, "_warm_remote_auth_cache", lambda *_a, **_kw: record("warm"))

        rc = main([
            "ssh",
            "cs-diag",
            "--remote-cmd",
            "echo ok",
            "--auth-cache-warmup",
            "--timeout",
            "5",
        ])

        assert rc == 0
        assert "warm" in calls

    def test_overall_timeout_disconnects_and_releases_lock(
        self, tmp_path, monkeypatch, capsys
    ):
        calls: list[str] = []
        manager = _FakeManager(calls, hang_connect=True)
        locks = _patch_ssh_dependencies(monkeypatch, tmp_path, manager)

        rc = main([
            "ssh",
            "cs-timeout",
            "--no-relay",
            "--remote-cmd",
            "echo ok",
            "--timeout",
            "0.05",
        ])

        assert rc == 124
        assert "disconnect" in calls
        assert not list(locks.glob("*.lock"))
        assert "exceeded 0.05s" in capsys.readouterr().err


class TestSshClaimEnforcement:
    """The #897 exclusive worktree-keyed claim gates the ssh connect path."""

    def test_live_claim_conflict_bounces(self, monkeypatch, capsys):
        # Opt back into claim enforcement (conftest disables it by default) and
        # mock the lease seam so no real subprocess/host-state I/O happens.
        monkeypatch.delenv("AGENT_CODESPACES_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(
            "agent_codespaces.__main__.load_merged_config",
            lambda: SimpleNamespace(credentials=SimpleNamespace(relay_port=9857)),
        )
        monkeypatch.setattr(
            "agent_codespaces.lifecycle.account_for_codespace", lambda name: None,
        )
        from agent_codespaces import lease as lease_mod

        monkeypatch.setattr(
            lease_mod, "resolve_owner_worktree",
            lambda explicit=None, session_id=None: "/wt/mine",
        )
        monkeypatch.setattr(
            lease_mod, "active_worktree_ids", lambda: {"/wt/other", "/wt/mine"},
        )

        def _boom(cs, owner, **kw):
            raise lease_mod.ClaimConflict(cs, "/wt/other", "host-x", 4321)

        monkeypatch.setattr(lease_mod, "claim", _boom)

        rc = main(["ssh", "cs-claimed", "--no-relay"])
        assert rc == _BUSY_EXIT
        err = capsys.readouterr().err
        assert "BUSY" in err
        assert "/wt/other" in err  # names the current owner

    def test_claim_acquired_for_resolved_owner(self, monkeypatch):
        # When the CodeSpace is free the claim is acquired for the resolved owner
        # and the connect proceeds (we short-circuit right after via a sentinel).
        monkeypatch.delenv("AGENT_CODESPACES_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(
            "agent_codespaces.__main__.load_merged_config",
            lambda: SimpleNamespace(credentials=SimpleNamespace(relay_port=9857)),
        )
        monkeypatch.setattr(
            "agent_codespaces.lifecycle.account_for_codespace", lambda name: None,
        )
        from agent_codespaces import lease as lease_mod

        monkeypatch.setattr(
            lease_mod, "resolve_owner_worktree",
            lambda explicit=None, session_id=None: "/wt/mine",
        )
        monkeypatch.setattr(lease_mod, "active_worktree_ids", lambda: {"/wt/mine"})

        seen = {}

        class _Stop(Exception):
            pass

        def _claim(cs, owner, **kw):
            seen["cs"] = cs
            seen["owner"] = owner
            raise _Stop  # short-circuit before the real connect

        monkeypatch.setattr(lease_mod, "claim", _claim)

        with pytest.raises(_Stop):
            main(["ssh", "cs-free", "--no-relay"])
        assert seen == {"cs": "cs-free", "owner": "/wt/mine"}

    def test_coordination_rejection_precedes_status_clear_and_connect(
        self,
        monkeypatch,
        capsys,
    ):
        monkeypatch.delenv("AGENT_CODESPACES_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(
            "agent_codespaces.__main__.load_merged_config",
            lambda: SimpleNamespace(credentials=SimpleNamespace(relay_port=9857)),
        )
        monkeypatch.setattr(
            "agent_codespaces.lifecycle.account_for_codespace", lambda name: None,
        )
        from agent_codespaces import lease as lease_mod

        monkeypatch.setattr(
            lease_mod,
            "resolve_owner_worktree",
            lambda explicit=None, session_id=None: "/wt/mine",
        )
        monkeypatch.setattr(
            lease_mod, "active_worktree_ids", lambda: {"/wt/mine"}
        )
        monkeypatch.setattr(
            lease_mod,
            "claim",
            lambda *a, **k: (_ for _ in ()).throw(
                lease_mod.CoordinationRejected(
                    "knowledge_binding_required: repair binding"
                )
            ),
        )
        monkeypatch.setattr(
            cli,
            "_clear_status_quietly",
            lambda name: pytest.fail("rejected operation cleared status"),
        )

        rc = main(["ssh", "cs-blocked", "--no-relay"])
        assert rc == _COORDINATION_EXIT
        assert "knowledge_binding_required" in capsys.readouterr().err


class TestSshSessionHooks:
    """``_ssh_session`` keyword hooks used by the detached ``copilot`` launch."""

    def _run(self, tmp_path, monkeypatch, *, settle: bool):
        calls: list[str] = []
        manager = _FakeManager(calls)
        _patch_ssh_dependencies(monkeypatch, tmp_path, manager)

        async def record(name, value=None):
            calls.append(name)
            return value

        monkeypatch.setattr(cli, "_provision_relay_helpers", lambda *_a: record("relay"))
        monkeypatch.setattr(cli, "_verify_remote_auth", lambda *_a, **_kw: record("auth"))
        monkeypatch.setattr(cli, "_provision_dotfiles", lambda *_a, **_kw: record("dotfiles"))
        monkeypatch.setattr(cli, "_provision_harness", lambda *_a, **_kw: record("harness"))
        monkeypatch.setattr(
            cli, "_register_codespace_plugins",
            lambda *_a, **_kw: record("register", ["/stage/example-agent"]),
        )
        monkeypatch.setattr(cli, "_provision_repo_hooks", lambda *_a, **_kw: record("hooks"))
        monkeypatch.setattr(cli, "_stage_plugins", lambda *_a, **_k: record("stage", []))
        monkeypatch.setattr(cli, "_warm_remote_auth_cache", lambda *_a, **_kw: record("warm"))
        monkeypatch.setattr(
            "agent_codespaces.lease.claim_for_connect", lambda *_a, **_k: "holder-ref",
        )

        async def settle_spy(*_a, **_k):
            calls.append("settle")
            return True

        monkeypatch.setattr(cli, "_settle_codespace_on_disconnect", settle_spy)
        seen: dict = {}

        def builder(plugin_dirs):
            seen["plugin_dirs"] = list(plugin_dirs)
            return "agent-worktrees embody --anchor --json"

        def sink(result):
            seen["result"] = result
            return 0

        ns = SimpleNamespace(
            name="cs-hook", stdio=False, remote_cmd="placeholder", timeout=30.0,
            connect_timeout=None, no_provision=False, no_relay=False,
            auth_cache_warmup=True, repo="example/repo", effort=None, session_id=None,
            stage_plugins=[], force=False, force_claim=False,
        )
        rc = cli._ssh_session(
            ns, remote_cmd_builder=builder, result_sink=sink, settle_on_disconnect=settle,
        )
        return rc, calls, seen

    def test_builder_gets_full_provisioning_and_staged_plugin_dirs(self, tmp_path, monkeypatch, capsys):
        rc, calls, seen = self._run(tmp_path, monkeypatch, settle=True)
        assert rc == 0
        for step in ("dotfiles", "harness", "register", "hooks", "warm", "exec_command"):
            assert step in calls, step
        assert seen["plugin_dirs"] == ["/stage/example-agent"]
        assert seen["result"].stdout == "ok"
        assert capsys.readouterr().out == ""  # the sink, not stdout, got the result

    def test_settle_on_disconnect_false_keeps_the_claim_active(self, tmp_path, monkeypatch):
        _rc, calls, _seen = self._run(tmp_path, monkeypatch, settle=False)
        assert "settle" not in calls

    def test_settle_on_disconnect_default_still_settles(self, tmp_path, monkeypatch):
        _rc, calls, _seen = self._run(tmp_path, monkeypatch, settle=True)
        assert "settle" in calls

    def test_portable_preparation_retains_relay_auth_and_private_stdin(self, tmp_path, monkeypatch):
        calls = []
        seen = {}

        class Manager(_FakeManager):
            async def exec_command(self, name, command, **kwargs):
                seen["command"], seen["input"] = command, kwargs.get("input_bytes")
                return await super().exec_command(name, command, **kwargs)

        _patch_ssh_dependencies(monkeypatch, tmp_path, Manager(calls))

        async def record(name):
            calls.append(name)

        for attribute in ("_provision_dotfiles", "_provision_harness", "_provision_repo_hooks"):
            monkeypatch.setattr(cli, attribute, lambda *a, **k: pytest.fail("full guest provisioning"))
        monkeypatch.setattr(cli, "_provision_relay_helpers", lambda *a: record("relay"))
        monkeypatch.setattr(cli, "_verify_remote_auth", lambda *a, **k: record("auth"))
        monkeypatch.setattr(cli, "_warm_remote_auth_cache", lambda *a, **k: record("warm"))
        monkeypatch.setattr("agent_codespaces.lease.claim_for_connect", lambda *a, **k: "holder")
        monkeypatch.setattr(cli, "_settle_codespace_on_disconnect", lambda *a: pytest.fail("settled live launch"))
        policy_context = json.dumps({
            "schema": "agent-bridge.receiving-policy", "version": 1, "marketplaceId": "",
        })

        async def prepare(*args, **kwargs):
            seen["context"] = kwargs["receiving_context"]
            calls.append("prepare")
            return ["/scoped/plugin"]

        monkeypatch.setattr(cli, "_register_codespace_plugins", prepare)

        def builder(directories):
            assert directories == ["/scoped/plugin"]
            calls.append("build")
            return "selected-receiver"

        def stdin():
            assert calls.index("prepare") < calls.index("auth") < calls.index("build")
            return b"private-transport-envelope"

        args = SimpleNamespace(
            name="cs-hook", stdio=False, remote_cmd="placeholder", timeout=30,
            no_provision=False, no_relay=False, repo=None, auth_cache_warmup=True,
        )
        assert cli._ssh_session(
            args, remote_cmd_builder=builder, remote_input_builder=stdin,
            receiving_context=policy_context, settle_on_disconnect=False,
            result_sink=lambda result: result.exit_code,
        ) == 0
        assert seen["context"] == policy_context
        assert seen["input"] == b"private-transport-envelope"
        assert "private-transport-envelope" not in seen["command"]
        assert calls.index("relay") < calls.index("prepare") < calls.index("auth")
        assert "disconnect" in calls

    def test_portable_managed_identity_refuses_before_claim(self, monkeypatch):
        monkeypatch.setattr(
            "agent_codespaces.lease.claim_for_connect", lambda *a, **k: pytest.fail("claimed"),
        )
        context = json.dumps({
            "schema": "agent-bridge.receiving-policy", "version": 1, "marketplaceId": "",
        })
        with pytest.raises(ValueError, match="managed worktree"):
            cli._ssh_session(
                SimpleNamespace(stdio=False, plugin_worktree_id="managed-id"),
                remote_cmd_builder=lambda dirs: "receiver", receiving_context=context,
            )
