"""Tests for sub-directory targeting (--subdir) and isolated plugin policy (--plugin-policy)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from agent_bridge import session_start_models, spawn_target, subtree_targeting, venue_plugins


class TestSubdirAndPolicyValidation:
    def test_normalizes_relative_subdir(self) -> None:
        assert subtree_targeting.normalize_subdir("sub/app/") == "sub/app"
        assert subtree_targeting.normalize_subdir("sub\\app\\") == "sub/app"
        assert subtree_targeting.normalize_subdir(None) is None

    @pytest.mark.parametrize(
        "bad",
        [
            "", "   ", "/", "/sub/app", "\\sub\\app", ".", "..", "../escape",
            "sub/../other", "sub/./app", "C:/sub/app", r"\\host\share\app",
            "a\x00b", "sub/app\n", "\tsub/app",
        ],
    )
    def test_rejects_unsafe_subdir(self, bad: str) -> None:
        with pytest.raises(ValueError):
            subtree_targeting.normalize_subdir(bad)

    def test_validates_plugin_policy(self) -> None:
        assert subtree_targeting.normalize_plugin_policy("inherit") == "inherit"
        assert subtree_targeting.normalize_plugin_policy("isolated") == "isolated"
        assert subtree_targeting.normalize_plugin_policy(None) is None
        with pytest.raises(ValueError, match="invalid plugin_policy"):
            subtree_targeting.normalize_plugin_policy("none")

    def test_start_session_request_normalizes_and_validates(self) -> None:
        req = session_start_models.StartSessionRequest(
            agent="box", target_dir="/tmp/wt", subdir="sub/app/", plugin_policy="isolated",
        )
        assert req.subdir == "sub/app"
        assert req.plugin_policy == "isolated"
        with pytest.raises(ValueError):
            session_start_models.StartSessionRequest(agent="box", subdir="../escape")


class TestSpawnTargetSubtreeAndIsolation:
    def test_local_subdir_resolution_and_plugin_isolation(self, tmp_path: Path) -> None:
        wt = tmp_path / "wt"
        sub = wt / "sub" / "app"
        sub.mkdir(parents=True)
        target = spawn_target.SpawnTarget(
            type="local",
            cwd=str(wt),
            explicit_cwd=True,
            local_plugin_preparation=True,
            copilot_args=["--allow-all", "--plugin-dir", "/parent/plugin", "--model", "fast"],
            static_plugin_args={"base": ["--allow-all"], "automatic": ["--plugin-dir", "/parent/plugin"]},
        )

        subtree_targeting.apply_to_spawn_target(target, subdir="sub/app", plugin_policy="isolated")

        # Base cwd stays unchanged so resolve_local_launch applies subdir once (no double-suffixing).
        assert target.cwd == str(wt)
        assert Path(subtree_targeting.resolve_local_subdir(target.cwd, target.subdir or "")) == sub.resolve()
        assert target.subdir == "sub/app"
        assert target.plugin_policy == "isolated"
        # local_plugin_preparation remains enabled so prepare_local_plugins prunes stale
        # projection-owned entries on reused checkouts while skipping parent related.yaml.
        assert target.local_plugin_preparation is True
        assert target.copilot_args == ["--allow-all", "--model", "fast"]
        assert target.static_plugin_args == {"base": ["--allow-all"], "automatic": []}

    def test_managed_worktree_target_preserves_uses_worktree_owner(self) -> None:
        target = spawn_target.SpawnTarget(type="local", project="example", cwd=None, explicit_cwd=False)
        subtree_targeting.apply_to_spawn_target(target, subdir="sub/app", plugin_policy="isolated")
        assert target.uses_worktree_owner is True
        assert target.subdir == "sub/app"

    def test_local_subdir_rejects_missing_directory(self, tmp_path: Path) -> None:
        wt = tmp_path / "wt"
        wt.mkdir()
        target = spawn_target.SpawnTarget(type="local", cwd=str(wt), explicit_cwd=True)
        with pytest.raises(ValueError, match="does not exist"):
            subtree_targeting.apply_to_spawn_target(target, subdir="sub/missing")

    def test_container_keeps_base_workspace_and_roundtrips_subtree(self) -> None:
        target = spawn_target.SpawnTarget(
            type="command",
            container={"name": "dev-1", "workspace_folder": "/workspaces/repo"},
        )
        subtree_targeting.apply_to_spawn_target(target, subdir="sub/app", plugin_policy="isolated")

        assert target.container is not None
        # Container metadata retains the base root so session_start/recovery suffixes once.
        assert target.container["workspace_folder"] == "/workspaces/repo"
        assert target.container["plugin_policy"] == "isolated"
        assert subtree_targeting.resolve_remote_subdir(target.container["workspace_folder"], target.subdir) == "/workspaces/repo/sub/app"
        raw = target.to_json()
        restored = spawn_target.SpawnTarget.from_json(raw)
        assert restored.subdir == "sub/app"
        assert restored.plugin_policy == "isolated"
        assert restored.container is not None
        assert restored.container["workspace_folder"] == "/workspaces/repo"
        assert restored.container["plugin_policy"] == "isolated"

    def test_container_child_argv_retargets_cd_to_remote_cwd(self) -> None:
        from agent_bridge.session_manager import _container_remote_child_argv

        wrapped = "unset GIT_DIR; export PATH=/opt/bin:$PATH; cd /workspaces/repo && copilot --acp"
        argv = _container_remote_child_argv(
            {"name": "dev-1", "workspace_folder": "/workspaces/repo", "acp_command": wrapped},
            {},
            [],
            remote_cwd="/workspaces/repo/sub/app",
        )
        joined = " ".join(argv)
        assert "export PATH=/opt/bin:$PATH;" in joined
        assert "cd /workspaces/repo &&" not in joined
        assert "cd /workspaces/repo/sub/app && copilot --acp" in joined
        assert "_ab_root=$(cd -P -- /workspaces/repo && pwd -P)" in joined

    def test_codespace_subtree_retargets_command_and_propagates_isolated_policy(self) -> None:
        cs = {"name": "cs-1", "acp_command": "cd /workspaces/repo && copilot --acp"}
        cwd, cmd = subtree_targeting.apply_codespace_subtree(
            cs, "/workspaces/repo", subdir="sub/app", plugin_policy="isolated",
        )
        assert cwd == "/workspaces/repo/sub/app"
        assert cmd.endswith("cd /workspaces/repo/sub/app && copilot --acp")
        assert "_ab_root=$(cd -P -- /workspaces/repo && pwd -P)" in cmd
        assert cs["subdir"] == "sub/app"
        assert cs["plugin_policy"] == "isolated"

    def test_client_start_session_requires_subtree_capability_on_older_daemon(self) -> None:
        from agent_bridge.client import BridgeClient, BridgeClientError

        client = BridgeClient("http://127.0.0.1:1", token="test-token")
        seen_calls: list[tuple[str, str]] = []

        def _fake_request(method: str, path: str, *_args: object, **_kwargs: object) -> dict[str, object]:
            seen_calls.append((method, path))
            if path == "/health":
                return {"protocol_version": 52, "min_protocol_version": 1, "capabilities": {}}
            raise AssertionError("POST should not be sent to a daemon lacking subtree_targeting")

        client._request = _fake_request  # type: ignore[method-assign]
        with pytest.raises(BridgeClientError) as exc_info:
            client.start_session(agent="box", target_dir="/tmp/wt", subdir="sub/app")
        assert exc_info.value.status == 426
        assert seen_calls == [("GET", "/health")]

    def test_cli_create_rejects_subdir_and_plugin_policy_with_cli_mode(self) -> None:
        from agent_bridge import session_targeting_cli

        args = argparse.Namespace(
            target="codespace:c1", cli=True, detach=False, receiving_support=None,
            require_agent_hosting=False, charter=None, subdir="sub/app", plugin_policy=None,
            anchor_direct=False, anchor_break_glass=None,
            creation_key=None, worktree_writer_file=None, dispatch_origin_file=None,
            provider_instance=False,
        )
        with pytest.raises(SystemExit) as exc_info:
            session_targeting_cli._cmd_create(args)
        assert exc_info.value.code == 2

    def test_ordinary_spawn_target_omits_subtree_metadata(self) -> None:
        target = spawn_target.SpawnTarget(type="local", cwd="/tmp/wt")
        raw = json.loads(target.to_json())
        overrides = (raw.get("venue") or {}).get(spawn_target.REQUEST_OVERRIDES_KEY, {})
        assert "subtree" not in overrides

    def test_remote_subdir_joining(self) -> None:
        assert subtree_targeting.resolve_remote_subdir("/workspaces/repo", "sub/app") == "/workspaces/repo/sub/app"
        assert subtree_targeting.resolve_remote_subdir("/workspaces/repo/", "sub/app/") == "/workspaces/repo/sub/app"
        assert subtree_targeting.resolve_remote_subdir("/workspaces/repo", None) == "/workspaces/repo"


class TestIsolatedPluginPreparation:
    @pytest.mark.asyncio
    async def test_venue_plugin_plan_returns_empty_when_isolated(self) -> None:
        plan = await venue_plugins.venue_plugin_plan(
            {"name": "c1", "repo": "example", "plugin_policy": "isolated"},
        )
        assert plan == {"plugins": []}

    @pytest.mark.asyncio
    async def test_prepare_venue_plugins_prunes_reused_remote_checkout_when_isolated(self) -> None:
        seen_scripts: list[str] = []

        class _RecordingTransport:
            async def run(
                self, command: str, *, input_bytes: bytes = b"", timeout: int = 0,
            ) -> tuple[int, str, str]:
                assert command == "bash -ls"
                seen_scripts.append(input_bytes.decode("utf-8"))
                return 0, "", ""

        dirs = await venue_plugins.prepare_venue_plugins(
            {"name": "c1", "repo": "example", "workspace_folder": "/workspaces/repo"},
            _RecordingTransport(),
            "/workspaces/repo/sub/app",
            plugin_policy="isolated",
        )
        assert dirs == []
        assert len(seen_scripts) == 1
        assert "copilot-venue-plugins/ownership.json" in seen_scripts[0]
        assert ".venue-plugins.lock" in seen_scripts[0]
        assert "-u GIT_DIR" in seen_scripts[0]
        assert "_ab_root=$(cd -P -- /workspaces/repo && pwd -P)" in seen_scripts[0]
        assert "marketplaceOrigins" in seen_scripts[0]
        assert "ISOLATED_PRUNE_PY" in seen_scripts[0]
        assert "((settings_p, data), (receipt_p, rec))" in seen_scripts[0]
        assert "r_changed" in seen_scripts[0]
        assert "os.O_WRONLY | os.O_CREAT | os.O_EXCL" in seen_scripts[0]
        assert "uuid.uuid4().hex" in seen_scripts[0]
        assert "state.resolve().is_relative_to(git_dir)" in seen_scripts[0]
        assert "sdir.resolve().is_relative_to(repo)" in seen_scripts[0]

    @pytest.mark.asyncio
    async def test_prepare_venue_plugins_guards_containment_before_inherited_prep(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen_scripts: list[str] = []

        async def _fake_plan(*_args: object, **_kwargs: object) -> dict[str, object]:
            return {"plugins": [], "marketplaces": {}}

        class _RecordingTransport:
            boundary = "container"

            async def run(
                self, command: str, *, input_bytes: bytes = b"", timeout: int = 0,
            ) -> tuple[int, str, str]:
                seen_scripts.append(input_bytes.decode("utf-8"))
                return 0, "__VENUE_PLUGINS__{}", ""

        monkeypatch.setattr(venue_plugins, "venue_plugin_plan", _fake_plan)
        dirs = await venue_plugins.prepare_venue_plugins(
            {"name": "c1", "repo": "example", "workspace_folder": "/workspaces/repo"},
            _RecordingTransport(),
            "/workspaces/repo/sub/app",
            plugin_policy="inherit",
        )
        assert dirs == []
        assert len(seen_scripts) == 1
        guard_pos = seen_scripts[0].find("_ab_root=$(cd -P -- /workspaces/repo && pwd -P)")
        prep_pos = seen_scripts[0].find("VENUE_PLUGIN_PREPARE")
        assert 0 <= guard_pos < prep_pos

    @pytest.mark.asyncio
    async def test_prepare_local_plugins_skips_when_isolated(self, tmp_path: Path) -> None:
        target = spawn_target.SpawnTarget(type="local", cwd=str(tmp_path), plugin_policy="isolated")
        ctx: dict[str, object] = {}
        result = await venue_plugins.prepare_local_plugins(target, str(tmp_path), {}, prepared_context=ctx)
        assert result is None
        assert ctx["applicable"] is False
        assert ctx["plugins"] == []

    @pytest.mark.asyncio
    async def test_prepare_local_plugins_prunes_stale_projected_plugins_on_reused_checkout(
        self, tmp_path: Path,
    ) -> None:
        import subprocess

        repo = tmp_path / "repo"
        sub = repo / "sub" / "app"
        sub.mkdir(parents=True)
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        git_dir = Path(
            subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--absolute-git-dir"],
                check=True, capture_output=True, text=True,
            ).stdout.strip(),
        )
        # Create a decoy repo and pass its GIT_DIR/GIT_WORK_TREE in env to prove
        # inherited Git selectors never redirect cleanup to another checkout.
        decoy = tmp_path / "decoy"
        decoy.mkdir()
        subprocess.run(["git", "init", str(decoy)], check=True, capture_output=True)
        decoy_git_dir = Path(
            subprocess.run(
                ["git", "-C", str(decoy), "rev-parse", "--absolute-git-dir"],
                check=True, capture_output=True, text=True,
            ).stdout.strip(),
        )
        decoy_settings = decoy / ".github" / "copilot" / "settings.local.json"
        decoy_settings.parent.mkdir(parents=True, exist_ok=True)
        decoy_settings.write_text(json.dumps({"enabledPlugins": {"keep@decoy": True}}), encoding="utf-8")
        decoy_ownership = decoy_git_dir / "copilot-venue-plugins" / "ownership.json"
        decoy_ownership.parent.mkdir(parents=True, exist_ok=True)
        decoy_ownership.write_text(json.dumps({"enabledPlugins": {"keep@decoy": True}}), encoding="utf-8")

        authored_settings = repo / ".github" / "copilot" / "settings.json"
        authored_settings.parent.mkdir(parents=True, exist_ok=True)
        authored_settings.write_text(
            json.dumps({"enabledPlugins": {"child@shared-mp": True}}),
            encoding="utf-8",
        )
        subtree_settings = sub / ".github" / "copilot" / "settings.json"
        subtree_settings.parent.mkdir(parents=True, exist_ok=True)
        subtree_settings.write_text(
            json.dumps({"enabledPlugins": {"island@subtree-mp": True}}),
            encoding="utf-8",
        )
        settings_path = repo / ".github" / "copilot" / "settings.local.json"
        settings_path.write_text(
            json.dumps({
                "enabledPlugins": {
                    "projected-parent@unused-mp": True,
                    "operator-authored@custom": True,
                },
                "extraKnownMarketplaces": {
                    "unused-mp": {"source": {"source": "directory", "path": "/tmp/unused"}},
                    "shared-mp": {"source": {"source": "directory", "path": "/tmp/shared"}},
                    "subtree-mp": {"source": {"source": "directory", "path": "/tmp/subtree"}},
                    "restored-mp": {"source": {"source": "directory", "path": "/tmp/staged"}},
                },
            }),
            encoding="utf-8",
        )
        ownership_path = git_dir / "copilot-venue-plugins" / "ownership.json"
        ownership_path.parent.mkdir(parents=True, exist_ok=True)
        ownership_path.write_text(
            json.dumps({
                "enabledPlugins": {"projected-parent@unused-mp": True},
                "extraKnownMarketplaces": {
                    "unused-mp": {"source": {"source": "directory", "path": "/tmp/unused"}},
                    "shared-mp": {"source": {"source": "directory", "path": "/tmp/shared"}},
                    "subtree-mp": {"source": {"source": "directory", "path": "/tmp/subtree"}},
                    "restored-mp": {"source": {"source": "directory", "path": "/tmp/staged"}},
                },
                "marketplaceOrigins": {
                    "restored-mp": {"source": {"source": "github", "repo": "org/original"}},
                },
                "marketplaceOriginActive": {"restored-mp": True},
            }),
            encoding="utf-8",
        )

        target = spawn_target.SpawnTarget(
            type="local", cwd=str(repo), subdir="sub/app", plugin_policy="isolated",
        )
        ctx: dict[str, object] = {}
        poisoned_env = {"GIT_DIR": str(decoy_git_dir), "GIT_WORK_TREE": str(decoy)}
        result = await venue_plugins.prepare_local_plugins(target, str(sub), poisoned_env, prepared_context=ctx)
        assert result is None
        assert ctx["applicable"] is False
        updated = json.loads(settings_path.read_text(encoding="utf-8"))
        assert "projected-parent@unused-mp" not in updated["enabledPlugins"]
        assert updated["enabledPlugins"]["operator-authored@custom"] is True
        assert "unused-mp" not in updated["extraKnownMarketplaces"]
        assert "shared-mp" in updated["extraKnownMarketplaces"]
        assert "subtree-mp" in updated["extraKnownMarketplaces"]
        assert updated["extraKnownMarketplaces"]["restored-mp"] == {
            "source": {"source": "github", "repo": "org/original"},
        }
        # Decoy repo remained completely untouched despite GIT_DIR/GIT_WORK_TREE.
        assert json.loads(decoy_settings.read_text(encoding="utf-8"))["enabledPlugins"] == {"keep@decoy": True}


class TestShellRetargetingAndVenueRefusals:
    def test_retarget_acp_command_handles_double_dash_and_adjacent_quoted_words(self) -> None:
        import shlex

        cmd_dd = "cd -- /workspaces/repo && copilot --acp"
        assert subtree_targeting.retarget_acp_command_cwd(cmd_dd, "/workspaces/repo/sub/app") == (
            "cd /workspaces/repo/sub/app && copilot --acp"
        )
        apostrophe_root = shlex.quote("/workspaces/repo's tree")
        cmd_adj = f"cd {apostrophe_root} && copilot --acp"
        retargeted = subtree_targeting.retarget_acp_command_cwd(cmd_adj, "/workspaces/repo's tree/sub/app")
        assert retargeted.count("cd ") == 1
        assert retargeted.endswith("&& copilot --acp")

    def test_unsupported_venues_rejected_before_launch(self) -> None:
        from agent_bridge import remote_acp_sessions
        from agent_bridge.session_start_models import StartSessionRequest

        assert remote_acp_sessions.has_local_launch_options(StartSessionRequest(subdir="sub/app")) is True
        assert remote_acp_sessions.has_local_launch_options(StartSessionRequest(plugin_policy="isolated")) is True

        remote_target = spawn_target.SpawnTarget(type="remote-acp", cwd="/")
        with pytest.raises(ValueError, match="remote-acp"):
            subtree_targeting.apply_to_spawn_target(remote_target, subdir="sub/app")
        with pytest.raises(ValueError, match="remote-acp"):
            subtree_targeting.apply_to_spawn_target(remote_target, plugin_policy="isolated")

        ssh_target = spawn_target.SpawnTarget(type="ssh", host="box-1", cwd="/home/user/repo")
        with pytest.raises(ValueError, match="SSH"):
            subtree_targeting.apply_to_spawn_target(ssh_target, subdir="sub/app")

        driver_exec_target = spawn_target.SpawnTarget(
            type="command",
            cwd="/tmp",
            spawn_command=["/opt/bin/agent-containers", "exec", "--stdio", "demo-1"],
            venue={"provider": "agent-containers", "transport": "driver-exec", "workspace_folder": "/workspaces/repo"},
        )
        with pytest.raises(ValueError, match="driver-exec"):
            subtree_targeting.apply_to_spawn_target(driver_exec_target, subdir="sub/app")

    def test_effective_session_cwd_keeps_base_target_cwd_separate_for_local_new_and_load(
        self, tmp_path: Path,
    ) -> None:
        repo = tmp_path / "repo"
        sub = repo / "sub" / "app"
        sub.mkdir(parents=True)
        target = spawn_target.SpawnTarget(type="local", cwd=str(repo), subdir="sub/app")
        resolved = subtree_targeting.effective_session_cwd(target, target.cwd)
        assert resolved == str(sub.resolve())
        assert target.cwd == str(repo)


class TestCliArgs:
    def test_add_subtree_args_parses_flags(self) -> None:
        parser = argparse.ArgumentParser()
        subtree_targeting.add_subtree_args(parser)
        parsed = parser.parse_args(["--subdir", "sub/app", "--plugin-policy", "isolated"])
        assert parsed.subdir == "sub/app"
        assert parsed.plugin_policy == "isolated"


class TestCoreV2SubtreeTargeting:
    def test_acp_session_cwd_applies_subdir_without_mutating_checkout_root(self, tmp_path: Path) -> None:
        from agent_bridge.core_v2.transport_builder import acp_session_cwd

        host_cwd = "/home/example/.agent-bridge"
        driver_exec_meta: dict[str, object] = {
            "target": {
                "type": "command",
                "cwd": None,
                "explicit_cwd": False,
                "subdir": "sub/app",
                "venue": {
                    "provider": "agent-containers",
                    "transport": "driver-exec",
                    "workspace_folder": "/workspaces/project",
                },
            },
        }
        assert acp_session_cwd(driver_exec_meta, host_cwd) == "/workspaces/project/sub/app"
        assert driver_exec_meta["target"]["venue"]["workspace_folder"] == "/workspaces/project"  # type: ignore[index]

        container_meta: dict[str, object] = {
            "target": {
                "type": "command",
                "cwd": None,
                "explicit_cwd": False,
                "subdir": "sub/app",
                "container": {"name": "demo-1", "workspace_folder": "/workspaces/container-repo"},
            },
        }
        assert acp_session_cwd(container_meta, host_cwd) == "/workspaces/container-repo/sub/app"
        assert container_meta["target"]["container"]["workspace_folder"] == "/workspaces/container-repo"  # type: ignore[index]

        explicit_meta: dict[str, object] = {
            "target": {
                "type": "command",
                "cwd": "/workspaces/project/base",
                "explicit_cwd": True,
                "subdir": "sub/app",
                "venue": {"workspace_folder": "/workspaces/project"},
            },
        }
        assert acp_session_cwd(explicit_meta, host_cwd) == "/workspaces/project/base/sub/app"

        sub = tmp_path / "sub" / "app"
        sub.mkdir(parents=True)
        local_meta: dict[str, object] = {
            "target": {
                "type": "local",
                "cwd": str(tmp_path),
                "explicit_cwd": False,
                "subdir": "sub/app",
            },
        }
        assert acp_session_cwd(local_meta, str(tmp_path)) == str(sub.resolve())

    def test_build_venue_transport_applies_subdir_for_ssh_container_and_local(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agent_bridge.core_v2.transport_builder import (
            build_venue_transport,
            supports_core_v2_target,
        )

        monkeypatch.setattr("agent_bridge.portable_policy.selected_context", lambda: "ctx-1")

        # Subtree or isolated SSH-backed containers route through legacy preparation so
        # canonical containment checks and plugin cleanup run before launch.
        for policy in ("isolated", "inherit", None):
            container_target = spawn_target.SpawnTarget(
                type="command",
                cwd="/home/example/.agent-bridge",
                subdir="sub/app",
                plugin_policy=policy,
                container={
                    "name": "demo-1",
                    "workspace_folder": "/workspaces/project",
                    "ssh": {"host": "127.0.0.1", "port": 2222, "user": "vscode"},
                },
            )
            assert supports_core_v2_target(container_target) is False

        plain_container = spawn_target.SpawnTarget(
            type="command",
            cwd="/home/example/.agent-bridge",
            container={
                "name": "demo-1",
                "workspace_folder": "/workspaces/project",
                "ssh": {"host": "127.0.0.1", "port": 2222, "user": "vscode"},
            },
        )
        assert supports_core_v2_target(plain_container, platform="linux")
        for platform in ("win32", "darwin"):
            assert not supports_core_v2_target(plain_container, platform=platform)
            assert supports_core_v2_target(plain_container, platform=platform, retained_ssh=True)

        sub = tmp_path / "sub" / "app"
        sub.mkdir(parents=True)
        monkeypatch.setattr("agent_bridge.core_v2.transport_builder.sys.platform", "linux")
        direct_local = spawn_target.SpawnTarget(
            type="local", cwd=str(tmp_path), explicit_cwd=True, local_plugin_preparation=False,
        )
        subtree_targeting.apply_to_spawn_target(direct_local, subdir="sub/app", plugin_policy="isolated")
        assert direct_local.local_plugin_preparation is True
        # Subtree/isolated local targets also stay on legacy SessionManager so older
        # core_v2 rollback readers never silently fall back to a plain root target.
        assert supports_core_v2_target(direct_local) is False
        assert supports_core_v2_target(
            spawn_target.SpawnTarget(type="local", cwd=str(tmp_path), subdir="sub/app"),
        ) is False
        assert supports_core_v2_target(
            spawn_target.SpawnTarget(type="local", cwd=str(tmp_path), plugin_policy="isolated"),
        ) is False
        assert supports_core_v2_target(
            spawn_target.SpawnTarget(type="local", cwd=str(tmp_path)),
        ) is True

        # build_venue_transport still rejects unsupported subtree targets cleanly.
        local_meta: dict[str, object] = {
            "cwd": str(tmp_path),
            "target": {
                "type": "local",
                "cwd": str(tmp_path),
                "subdir": "sub/app",
                "plugin_policy": "isolated",
                "local_plugin_preparation": True,
            },
        }
        with pytest.raises(ValueError, match="Unsupported core_v2 target shape"):
            build_venue_transport("v2-local", local_meta)

    @pytest.mark.asyncio
    async def test_codespace_child_preparer_passes_effective_subdir_to_prepare_plugins(self) -> None:
        from agent_bridge.session_host.codespace_transport import codespace_child_preparer

        seen_workspaces: list[str | None] = []

        class _OkTransport:
            async def run(self, *_a: object, **_kw: object) -> tuple[int, str, str]:
                return 0, "", ""

        async def _fake_prepare(
            _target: dict[str, object], _transport: object, ws: str | None, **_kw: object,
        ) -> list[str]:
            seen_workspaces.append(ws)
            return []

        cs_target: dict[str, object] = {
            "name": "cs-1",
            "workspace_folder": "/workspaces/repo",
            "subdir": "sub/app",
            "plugin_policy": "isolated",
            "acp_command": "cd /workspaces/repo && copilot --acp",
        }
        preparer = codespace_child_preparer(
            cs_target,
            _OkTransport(),
            prelude="",
            controller_cwd=None,
            prepare_plugins=_fake_prepare,
            append_plugin_dirs=lambda cmd, _dirs: cmd,
        )
        argv = await preparer(["copilot", "--acp"])
        assert seen_workspaces == ["/workspaces/repo/sub/app"]
        assert "_ab_root=$(cd -P -- /workspaces/repo && pwd -P)" in argv[-1]
        assert "cd /workspaces/repo/sub/app && copilot --acp" in argv[-1]

    def test_facade_acp_driver_config_container_create_and_resume_with_subdir(self, tmp_path: Path) -> None:
        from agent_bridge.core_v2.actor_types import serialize_spawn_target
        from agent_bridge.core_v2.engine import SessionEngine
        from agent_bridge.core_v2.facade import CoreV2SessionFacade
        from agent_bridge.core_v2.session_view import SessionRegistryStore
        from agent_bridge.core_v2.transport_builder import build_venue_transport

        # Use real serialize_spawn_target() so subdir/plugin_policy live inside
        # venue._agent_bridge_request_overrides.subtree just like live v2 sessions.
        real_target = spawn_target.SpawnTarget(
            type="command",
            cwd="/home/example/.agent-bridge",
            explicit_cwd=False,
            subdir="sub/app",
            plugin_policy="isolated",
            venue={
                "provider": "agent-containers",
                "workspace_folder": "/workspaces/project",
            },
            container={
                "name": "demo-1",
                "workspace_folder": "/workspaces/project",
                "ssh": {"host": "127.0.0.1", "port": 2222, "user": "vscode"},
            },
        )
        serialized = serialize_spawn_target(real_target)
        assert "subdir" not in serialized
        assert "plugin_policy" not in serialized
        assert serialized["type"] == "remote-acp"
        assert "_core_v2_owned" not in serialized["venue"]
        assert serialized["venue"][spawn_target.REQUEST_OVERRIDES_KEY]["subtree"] == {
            "base_type": "command",
            "subdir": "sub/app",
            "plugin_policy": "isolated",
        }

        reg = SessionRegistryStore(tmp_path / "reg.db")
        reg.upsert(
            session_id="v2-container-sub",
            venue_id="container:demo-1",
            secret_hex="cd" * 32,
            cwd="/home/example/.agent-bridge",
            metadata={"target": serialized},
        )
        facade = CoreV2SessionFacade(
            legacy_manager=object(),
            engine=SessionEngine(tmp_path / "ops.db", driver_factory=lambda _connected: object()),  # type: ignore[arg-type,return-value]
            registry=reg,
            transport_factory=build_venue_transport,
            enabled=True,
        )
        create_cfg = facade._acp_driver_config_for("v2-container-sub")
        assert create_cfg.cwd == "/workspaces/project/sub/app"
        assert create_cfg.acp_session_id is None

        reg.update_acp_session_id("v2-container-sub", "acp-resumed-1")
        resume_cfg = facade._acp_driver_config_for("v2-container-sub", default_adopt=True)
        assert resume_cfg.cwd == "/workspaces/project/sub/app"
        assert resume_cfg.acp_session_id == "acp-resumed-1"
        assert resume_cfg.default_adopt is True
        persisted = reg.get("v2-container-sub")
        assert persisted is not None
        assert persisted.metadata["target"]["venue"]["workspace_folder"] == "/workspaces/project"

    @pytest.mark.asyncio
    async def test_creation_and_retained_recovery_owners_accept_effective_subtree_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agent_bridge.acquisition_contract import AcquisitionRefused
        from agent_bridge.creation_launch_owner import CreationLaunchOwner
        from agent_bridge.retained_session_recovery import RetainedRecovery
        from agent_bridge.runtime_custody import RuntimeCustodyError

        repo = tmp_path / "repo"
        sub = repo / "sub" / "app"
        sub.mkdir(parents=True)
        resolved_sub = str(sub.resolve())
        target = spawn_target.SpawnTarget(type="local", cwd=str(repo), subdir="sub/app")

        # CreationLaunchOwner.child_context must accept resolved_sub and reject root.
        c_owner = CreationLaunchOwner.__new__(CreationLaunchOwner)
        c_owner._target = target
        monkeypatch.setattr(
            c_owner, "request", type("_Req", (), {"key_digest": "k", "facts_digest": "f"})(), raising=False,
        )
        monkeypatch.setattr(c_owner, "require_current", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            "agent_bridge.creation_launch_owner.context_fields",
            lambda _self, argv, cwd: {"argv": argv, "cwd": cwd},
        )
        monkeypatch.setattr(
            "agent_bridge.creation_launch_owner.encode",
            lambda payload: json.dumps(payload),
        )
        encoded = c_owner.child_context(["copilot", "--acp"], resolved_sub)
        assert json.loads(encoded)["cwd"] == resolved_sub
        with pytest.raises(RuntimeCustodyError):
            c_owner.child_context(["copilot", "--acp"], str(repo))

        # LocalLaunchOwner.native_method must accept resolved_sub and reject root.
        reported: list[str] = []
        l_owner = CreationLaunchOwner.__new__(CreationLaunchOwner)
        l_owner._target = target
        l_owner._native_started = False
        l_owner.native_session_id = None
        monkeypatch.setattr(l_owner, "require_current", lambda *_a, **_kw: None)
        monkeypatch.setattr(l_owner, "_require_transport", lambda _client: None)
        monkeypatch.setattr(l_owner, "read_launch", lambda: {"started_at": 1.0})
        monkeypatch.setattr(l_owner, "report_launch", lambda native_sid: reported.append(native_sid))

        called_cwds: list[str] = []

        async def _fake_new(**kwargs: object) -> object:
            called_cwds.append(str(kwargs["cwd"]))
            return type("_Res", (), {"session_id": "acp-1"})()

        wrapped_new = l_owner.native_method(object(), "new", _fake_new)  # type: ignore[arg-type]
        with pytest.raises(RuntimeCustodyError):
            await wrapped_new(cwd=str(repo))
        await wrapped_new(cwd=resolved_sub)
        assert called_cwds == [resolved_sub]
        assert reported == ["acp-1"]

        # RetainedRecovery.native_method must accept resolved_sub and reject root.
        r_owner = RetainedRecovery.__new__(RetainedRecovery)
        monkeypatch.setattr(r_owner, "session", type("_Sess", (), {"target": target})(), raising=False)
        r_owner.native_rpc_started = False
        monkeypatch.setattr(r_owner, "require_native", lambda _client, _sid: None)
        monkeypatch.setattr("agent_bridge.retained_load_acceptance.prepare", lambda *_a, **_kw: {})
        monkeypatch.setattr("agent_bridge.retained_load_acceptance.record", lambda *_a, **_kw: None)
        monkeypatch.setattr("agent_bridge.retained_load_configuration.intent", lambda *_a, **_kw: None)
        monkeypatch.setattr("agent_bridge.retained_load_configuration.response", lambda *_a, **_kw: None)
        loaded_cwds: list[str] = []

        async def _fake_load(**kwargs: object) -> object:
            loaded_cwds.append(str(kwargs["cwd"]))
            return {"ok": True}

        wrapped_load = r_owner.native_method(object(), "acp-1", _fake_load)
        with pytest.raises(AcquisitionRefused):
            await wrapped_load(session_id="acp-1", cwd=str(repo))
        await wrapped_load(session_id="acp-1", cwd=resolved_sub)
        assert loaded_cwds == [resolved_sub]

    def test_require_child_admission_accepts_persisted_subdir_and_rejects_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import contextlib
        from agent_bridge.creation_launch_owner import require_child_admission
        from agent_bridge.runtime_custody import RuntimeCustodyError

        repo = tmp_path / "repo"
        sub = repo / "sub" / "app"
        sub.mkdir(parents=True)
        resolved_sub = str(sub.resolve())
        persisted = spawn_target.SpawnTarget(type="local", cwd=str(repo), subdir="sub/app")

        class _FakeDb:
            def execute_read(self, query: str, _params: tuple[object, ...]) -> list[dict[str, object]]:
                if "workspace_embodiments" in query:
                    return [{"key_digest": "k1"}]
                return [{"target_json": persisted.to_json()}]

        class _FakeAdmission:
            def document(self) -> dict[str, object]:
                return {"id": "adm-1"}

        class _FakeJournal:
            def __init__(self, _db: object) -> None:
                pass

            def read_launch(self, _orig: object, _hid: str) -> dict[str, object]:
                return {
                    "handoff": {
                        "admission": {"id": "adm-1"},
                        "consumer": {"session_id": "s1"},
                        "workspace": {"path": str(repo)},
                    },
                    "started_at": 1.0,
                    "result": None,
                }

        from collections.abc import Iterator

        @contextlib.contextmanager
        def _fake_child_db(*_a: object, **_kw: object) -> Iterator[tuple[object, object]]:
            yield _FakeDb(), _FakeAdmission()

        monkeypatch.setattr("agent_bridge.creation_launch_owner.child_database", _fake_child_db)
        monkeypatch.setattr(
            "agent_bridge.creation_launch_owner.original_creation",
            lambda _row, _kind: type("_Orig", (), {"facts_digest": "f1"})(),
        )
        monkeypatch.setattr("agent_bridge.creation_launch_owner.CreationJournal", _FakeJournal)

        value = {
            "version": 1, "installation": "i", "admission": "a", "producer": "p",
            "database_identity": "d", "handoff_id": "h1", "session_id": "s1",
            "argv": ["copilot", "--acp"], "cwd": resolved_sub,
            "operation": "workspace-creation", "key_digest": "k1", "facts_digest": "f1",
        }
        require_child_admission(value, cwd=resolved_sub, session_id="s1", argv=["copilot", "--acp"])
        with pytest.raises(RuntimeCustodyError):
            require_child_admission(value, cwd=str(repo), session_id="s1", argv=["copilot", "--acp"])

    def test_privileged_relay_rejects_isolated_policy_and_elevated_subdir(self) -> None:
        elevated_target = spawn_target.SpawnTarget(type="local", cwd="/tmp/wt", elevated=True)
        with pytest.raises(ValueError, match="elevated/privileged relay"):
            subtree_targeting.apply_to_spawn_target(elevated_target, plugin_policy="isolated")
        with pytest.raises(ValueError, match="elevated/privileged relay"):
            subtree_targeting.apply_to_spawn_target(elevated_target, subdir="sub/app")

        relay_target = spawn_target.SpawnTarget(
            type="command",
            cwd="/tmp/wt",
            elevated=True,
            spawn_command=["agent-bridge", "acp-relay", "--agent", "priv-agent"],
        )
        with pytest.raises(ValueError, match="elevated/privileged relay"):
            subtree_targeting.apply_to_spawn_target(relay_target, plugin_policy="isolated")

    @pytest.mark.asyncio
    async def test_new_writer_old_reader_hydrates_unrelated_and_refuses_subtree_on_rollback(self) -> None:
        from dataclasses import fields
        from agent_bridge import transport
        from agent_bridge.core_v2.transport_builder import supports_core_v2_target
        from agent_bridge.local_launch_owner import require_local
        from agent_bridge.runtime_custody import RuntimeCustodyError

        legacy_keys = {
            f.name for f in fields(spawn_target.SpawnTarget)
            if f.name not in {"subdir", "plugin_policy"}
        }

        def _old_reader_from_json(raw_json: str) -> spawn_target.SpawnTarget:
            data: dict[str, object] = dict(json.loads(raw_json))
            unexpected = set(data) - legacy_keys
            if unexpected:
                raise TypeError(f"Old SpawnTarget reader rejected unsupported fields: {sorted(unexpected)}")
            return spawn_target.SpawnTarget(**data)  # type: ignore[arg-type]

        ordinary_raw = spawn_target.SpawnTarget(type="local", cwd="/tmp/wt").to_json()
        subtree_raw = spawn_target.SpawnTarget(
            type="local", cwd="/tmp/wt", subdir="sub/app", plugin_policy="isolated",
        ).to_json()

        # Older reader deserializes both rows without TypeError (no _restore_rows abort)
        # and does not trigger _core_v2_owned orphan deletion on rollback, while refusing
        # spawn/require_local/core_v2 before any launch or plugin-inheritance side effect.
        assert "_core_v2_owned" not in subtree_raw
        old_ordinary = _old_reader_from_json(ordinary_raw)
        assert old_ordinary.type == "local"
        old_subtree = _old_reader_from_json(subtree_raw)
        assert old_subtree.type == "remote-acp"
        assert supports_core_v2_target(old_subtree) is False
        with pytest.raises(RuntimeCustodyError):
            require_local(old_subtree)
        with pytest.raises(ValueError, match="Remote ACP endpoints are connections"):
            await transport.spawn(old_subtree)

        # New reader restores base type, subdir, and plugin_policy cleanly.
        restored = spawn_target.SpawnTarget.from_json(subtree_raw)
        assert restored.type == "local"
        assert restored.remote_acp is None
        assert restored.subdir == "sub/app"
        assert restored.plugin_policy == "isolated"
        require_local(restored)

    def test_remote_subdir_guard_exits_on_missing_root_and_subdir(self, tmp_path: Path) -> None:
        import shutil
        import subprocess
        import sys

        root = tmp_path / "repo"
        sub = root / "sub" / "app"
        sub.mkdir(parents=True)

        guard = subtree_targeting.remote_subdir_guard_prelude(root.as_posix(), sub.as_posix())
        assert "|| { echo" in guard
        assert "exit 1; } && " in guard

        if sys.platform.startswith("win"):
            return
        shell = shutil.which("sh") or shutil.which("bash")
        if not shell:
            pytest.skip("POSIX shell unavailable")

        missing_root_script = (
            subtree_targeting.remote_subdir_guard_prelude((tmp_path / "missing-root").as_posix(), sub.as_posix())
            + "true\necho REACHED\n"
        )
        res_missing_root = subprocess.run([shell, "-c", missing_root_script], capture_output=True, text=True)
        assert res_missing_root.returncode != 0
        assert "REACHED" not in res_missing_root.stdout

        missing_sub_script = (
            subtree_targeting.remote_subdir_guard_prelude(root.as_posix(), (root / "sub" / "nope").as_posix())
            + "true\necho REACHED\n"
        )
        res_missing_sub = subprocess.run([shell, "-c", missing_sub_script], capture_output=True, text=True)
        assert res_missing_sub.returncode != 0
        assert "REACHED" not in res_missing_sub.stdout

        valid_script = guard + "true\necho REACHED\n"
        res_valid = subprocess.run([shell, "-c", valid_script], capture_output=True, text=True)
        assert res_valid.returncode == 0
        assert "REACHED" in res_valid.stdout

    @pytest.mark.asyncio
    async def test_prepare_local_plugins_propagates_git_timeout_on_isolated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import subprocess

        def _timed_out(*_a: object, **_kw: object) -> object:
            raise subprocess.TimeoutExpired(cmd=["git"], timeout=30)

        monkeypatch.setattr(subprocess, "run", _timed_out)
        target = spawn_target.SpawnTarget(type="local", cwd=str(tmp_path), plugin_policy="isolated")
        with pytest.raises(subprocess.TimeoutExpired):
            await venue_plugins.prepare_local_plugins(target, str(tmp_path), {})

    def test_database_list_reconcile_and_gc_preserve_legacy_subtree_rows(self, tmp_path: Path) -> None:
        import time
        from agent_bridge.db import Database
        from agent_bridge.placement_locality import reconcile_interrupted_v2_reservations

        db = Database(tmp_path / "bridge.db")
        try:
            now = time.time()
            subtree_target = spawn_target.SpawnTarget(
                type="local", cwd=str(tmp_path), subdir="sub/app", plugin_policy="isolated",
            )
            genuine_v2_target = spawn_target.SpawnTarget(
                type="local", cwd=str(tmp_path), venue={"_core_v2_owned": True},
            )
            db.create_session(
                session_id="sub-starting", name="sub-s", agent_name=None, target_dir=str(tmp_path),
                target_type="local", status="starting", now=now - 100, target_json=subtree_target.to_json(),
            )
            db.create_session(
                session_id="v2-starting", name="v2-s", agent_name=None, target_dir=str(tmp_path),
                target_type="local", status="starting", now=now - 100, target_json=genuine_v2_target.to_json(),
            )
            db.create_session(
                session_id="sub-ended", name="sub-e", agent_name=None, target_dir=str(tmp_path),
                target_type="local", status="ended", now=now - 1000, target_json=subtree_target.to_json(),
            )
            db.create_session(
                session_id="v2-ended", name="v2-e", agent_name=None, target_dir=str(tmp_path),
                target_type="local", status="ended", now=now - 1000, target_json=genuine_v2_target.to_json(),
            )

            # 1. list_sessions() returns legacy subtree rows after restart and still hides genuine V2 rows.
            listed_ids = {row["id"] for row in db.list_sessions()}
            assert "sub-starting" in listed_ids
            assert "sub-ended" in listed_ids
            assert "v2-starting" not in listed_ids
            assert "v2-ended" not in listed_ids

            # 2. V2 reconciliation deletes orphaned genuine V2 STARTING rows, never legacy subtree rows.
            class _EmptyRegistry:
                def get(self, _sid: str) -> None:
                    return None

            class _FakeFacade:
                _registry = _EmptyRegistry()

                def _legacy_db(self) -> Database:
                    return db

            released = reconcile_interrupted_v2_reservations(_FakeFacade())
            assert released == 1
            assert db.get_session("sub-starting") is not None
            assert db.get_session("v2-starting") is None

            # 3. GC cleanup includes expired ended legacy subtree rows and still excludes genuine V2 rows.
            gc_ids = db.gc_eligible_session_ids(["ended"], cutoff_ts=now - 10)
            assert "sub-ended" in gc_ids
            assert "v2-ended" not in gc_ids
        finally:
            db.close()

    @pytest.mark.asyncio
    async def test_caller_affinity_reuse_rejects_mismatched_subdir_or_plugin_policy(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from collections.abc import Iterator
        import contextlib
        from fastapi import HTTPException
        from agent_bridge.routes import sessions as sessions_route
        from agent_bridge.session_start_models import StartSessionRequest
        from agent_bridge.session_status import SessionStatus

        existing_session = type(
            "_Existing",
            (),
            {
                "session_id": "sess-root-1",
                "name": "root-1",
                "status": SessionStatus.IDLE,
                "caller_session_id": None,
                "target": spawn_target.SpawnTarget(type="local", cwd="/tmp/wt"),
            },
        )()

        class _FakeMgr:
            def list_sessions(self) -> list[object]:
                return []

            @contextlib.contextmanager
            def start_admission(self) -> Iterator[None]:
                yield

        fake_state = type("_State", (), {"session_manager": _FakeMgr(), "agent_resolver": None})()
        fake_req = type("_Req", (), {"app": type("_App", (), {"state": fake_state})()})()
        req_subdir = StartSessionRequest(agent="box", caller_id="c1", subdir="sub/app")
        req_iso = StartSessionRequest(agent="box", caller_id="c1", plugin_policy="isolated")

        monkeypatch.setattr(sessions_route, "_find_reusable_session", lambda _m, _a, _c: existing_session)
        with pytest.raises(HTTPException) as exc1:
            await sessions_route.start_session(req_subdir, fake_req)
        assert exc1.value.status_code == 409

        with pytest.raises(HTTPException) as exc2:
            await sessions_route.start_session(req_iso, fake_req)
        assert exc2.value.status_code == 409

    def test_retarget_managed_launch_cmd_updates_native_dir_bindings(self, tmp_path: Path) -> None:
        root = tmp_path / "wt"
        sub = root / "sub" / "app"
        sub.mkdir(parents=True)
        root_s, sub_s = str(root), str(sub.resolve())

        cmd = [
            "pwsh.exe", "-File", "launch-command.ps1", "--",
            "-ExecutionDirectory", f"'{root_s}'",
            "--execution-directory", root_s,
            f"--execution-directory={root_s}",
            "-C", root_s,
            f"-C={root_s}",
            json.dumps(["-C", root_s]),
        ]
        retargeted = subtree_targeting.retarget_managed_launch_cmd(cmd, root_s, sub_s)
        assert retargeted[5] == f"'{sub_s}'"
        assert retargeted[7] == sub_s
        assert retargeted[8] == f"--execution-directory={sub_s}"
        assert retargeted[10] == sub_s
        assert retargeted[11] == f"-C={sub_s}"
        assert json.loads(retargeted[12]) == ["-C", sub_s]

    @pytest.mark.asyncio
    async def test_isolated_cleanup_relinquishes_ownership_when_operator_changes_setting(
        self, tmp_path: Path,
    ) -> None:
        import subprocess

        repo = tmp_path / "repo"
        sub = repo / "sub" / "app"
        sub.mkdir(parents=True)
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        git_dir = Path(
            subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--absolute-git-dir"],
                check=True, capture_output=True, text=True,
            ).stdout.strip(),
        )
        settings_path = repo / ".github" / "copilot" / "settings.local.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        # Operator explicitly changed projected-parent@mp from True -> False.
        settings_path.write_text(
            json.dumps({"enabledPlugins": {"projected-parent@mp": False}}),
            encoding="utf-8",
        )
        ownership_path = git_dir / "copilot-venue-plugins" / "ownership.json"
        ownership_path.parent.mkdir(parents=True, exist_ok=True)
        ownership_path.write_text(
            json.dumps({"enabledPlugins": {"projected-parent@mp": True}}),
            encoding="utf-8",
        )

        target = spawn_target.SpawnTarget(
            type="local", cwd=str(repo), subdir="sub/app", plugin_policy="isolated",
        )
        # First isolated cleanup must relinquish ownership in ownership.json.
        await venue_plugins.prepare_local_plugins(target, str(sub), {})
        updated_receipt = json.loads(ownership_path.read_text(encoding="utf-8"))
        assert "projected-parent@mp" not in updated_receipt["enabledPlugins"]
        assert json.loads(settings_path.read_text(encoding="utf-8"))["enabledPlugins"]["projected-parent@mp"] is False

        # Operator later re-enables the plugin explicitly -> second cleanup must preserve it.
        settings_path.write_text(
            json.dumps({"enabledPlugins": {"projected-parent@mp": True}}),
            encoding="utf-8",
        )
        await venue_plugins.prepare_local_plugins(target, str(sub), {})
        assert json.loads(settings_path.read_text(encoding="utf-8"))["enabledPlugins"]["projected-parent@mp"] is True

    def test_session_isolation_readback_covers_local_container_and_missing_dirs(
        self, tmp_path: Path,
    ) -> None:
        repo = tmp_path / "repo"
        sub = repo / "sub" / "app"
        sub.mkdir(parents=True)

        local_iso = spawn_target.SpawnTarget(
            type="local", cwd=str(repo), subdir="sub/app", plugin_policy="isolated",
        )
        assert subtree_targeting.session_isolation_readback(local_iso) == {
            "subdir": "sub/app",
            "effective_cwd": str(sub.resolve()),
            "plugin_policy": "isolated",
        }

        local_default = spawn_target.SpawnTarget(type="local", cwd=str(repo))
        assert subtree_targeting.session_isolation_readback(local_default) == {
            "subdir": None,
            "effective_cwd": str(repo),
            "plugin_policy": "inherit",
        }

        local_missing = spawn_target.SpawnTarget(
            type="local", cwd=str(repo), subdir="deleted/sub", plugin_policy="isolated",
        )
        assert subtree_targeting.session_isolation_readback(local_missing) == {
            "subdir": "deleted/sub",
            "effective_cwd": None,
            "plugin_policy": "isolated",
        }

        driver_exec = spawn_target.SpawnTarget(
            type="command",
            cwd=".",
            spawn_command=["agent-containers", "exec", "--stdio", "c1"],
            venue={
                "provider": "agent-containers",
                "transport": "driver-exec",
                "workspace_folder": "/workspaces/repo",
                "capabilities": {"driver_exec_subdir": True},
            },
            subdir="sub/app",
            plugin_policy="isolated",
        )
        assert subtree_targeting.session_isolation_readback(driver_exec) == {
            "subdir": "sub/app",
            "effective_cwd": "/workspaces/repo/sub/app",
            "plugin_policy": "isolated",
        }

    @pytest.mark.asyncio
    async def test_session_info_start_response_and_status_expose_isolation_readback(
        self, tmp_path: Path,
    ) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock, patch
        from agent_bridge.models import StartSessionResponse
        from agent_bridge.session_status import SessionStatus
        from agent_bridge.persisted_session_views import persisted_session_info
        from agent_bridge.routes.sessions import _session_info, get_session_status

        repo = tmp_path / "repo"
        sub = repo / "sub" / "app"
        sub.mkdir(parents=True)
        target = spawn_target.SpawnTarget(
            type="local", cwd=str(repo), subdir="sub/app", plugin_policy="isolated",
        )

        session = SimpleNamespace(
            session_id="s-iso",
            name="iso-session",
            agent_name="local-agent",
            caller_id="caller-1",
            caller_session_id="cs-1",
            acp_session_id="acp-1",
            target=target,
            status=SessionStatus.IDLE,
            pid=1234,
            turn_count=1,
            context_size=None,
            context_used=None,
            context_pct=None,
            usage_model=None,
            last_usage_at=None,
            created_at=1700000000.0,
            updated_at=1700000001.0,
            last_output_at=None,
            last_heartbeat_at=None,
            progress={},
            event_log=None,
            client=None,
            public_state=lambda: (SessionStatus.IDLE, False, "active"),
        )
        info = _session_info(session)  # type: ignore[arg-type]
        assert info.subdir == "sub/app"
        assert info.effective_cwd == str(sub.resolve())
        assert info.plugin_policy == "isolated"

        start_resp = StartSessionResponse(
            session_id="s-iso",
            name="iso-session",
            status=SessionStatus.IDLE,
            **subtree_targeting.session_isolation_readback(target),
        )
        assert start_resp.subdir == "sub/app"
        assert start_resp.effective_cwd == str(sub.resolve())
        assert start_resp.plugin_policy == "isolated"

        persisted = persisted_session_info(
            {
                "id": "s-iso",
                "name": "iso-session",
                "status": "idle",
                "target_json": target.to_json(),
                "created_at": 1700000000.0,
                "updated_at": 1700000001.0,
            },
            daemon_running=True,
        )
        assert persisted.subdir == "sub/app"
        assert persisted.effective_cwd == str(sub.resolve())
        assert persisted.plugin_policy == "isolated"

        mgr = MagicMock()
        mgr.get_session.return_value = session
        mgr.db.get_max_event_id.return_value = 0
        mgr.db.get_cursor.return_value = 0
        req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(session_manager=mgr)))
        with patch(
            "agent_bridge.session_inspection.inspect_session",
            new=AsyncMock(return_value={
                "liveness": "active",
                "last_output_at": None,
                "last_heartbeat_at": None,
            }),
        ):
            payload = await get_session_status("s-iso", req)  # type: ignore[arg-type]
        assert payload["target_dir"] == str(repo)
        assert payload["subdir"] == "sub/app"
        assert payload["effective_cwd"] == str(sub.resolve())
        assert payload["plugin_policy"] == "isolated"

    @pytest.mark.asyncio
    async def test_driver_exec_container_subdir_and_isolated_plugin_policy(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from unittest.mock import AsyncMock, patch
        from agent_bridge import transport

        target = spawn_target.SpawnTarget(
            type="command",
            user="dev",
            spawn_command=["agent-containers", "exec", "--stdio", "c1"],
            venue={
                "provider": "agent-containers",
                "transport": "driver-exec",
                "workspace_folder": "/workspaces/repo",
                "instance_id": "cid-1",
                "provider_command": ["agent-containers"],
                "security_profile": "trusted",
                "effective_security_profile": "trusted",
                "related_plugins": ["parent-plugin@mp"],
                "portable_receiving_policy": {"version": 1},
                "capabilities": {"driver_exec_subdir": True},
            },
        )
        subtree_targeting.apply_to_spawn_target(
            target, subdir="sub/app", plugin_policy="isolated",
        )
        assert target.subdir == "sub/app"
        assert target.plugin_policy == "isolated"
        # Isolated reuse must reach prepare_venue_plugins(..., plugin_policy="isolated")
        # so previously projected plugins from an inherited launch are pruned.
        prune_mock = AsyncMock(return_value=[])
        with patch("agent_bridge.venue_plugins.prepare_venue_plugins", new=prune_mock):
            assert await venue_plugins.prepare_driver_exec_plugins(target) == []
        prune_mock.assert_awaited_once()
        assert prune_mock.await_args is not None
        assert prune_mock.await_args.kwargs["plugin_policy"] == "isolated"
        assert prune_mock.await_args.args[2] == "/workspaces/repo"

        with (
            patch("agent_bridge.hosting_policy.require_target_hosting", new=AsyncMock()),
            patch("agent_bridge.portable_policy.selected_context", return_value="ctx"),
            patch("agent_bridge.venue_plugins.prepare_venue_plugins", new=AsyncMock(return_value=[])),
        ):
            _, env = await transport.prepare_command_launch(target)
        assert env["AGENT_CONTAINERS_EXEC_SUBDIR"] == "sub/app"
        assert "AGENT_CONTAINERS_EXEC_COPILOT_ARGS" not in env

        # core_v2 reserved-env scrub must also include AGENT_CONTAINERS_EXEC_SUBDIR.
        from agent_bridge.core_v2.local_driver_transport import (
            _RESERVED_CONTAINER_ENV,
            _SCRUBBED_LOCAL_ENV,
        )
        assert "AGENT_CONTAINERS_EXEC_SUBDIR" in _RESERVED_CONTAINER_ENV
        assert "AGENT_CONTAINERS_EXEC_SUBDIR" in _SCRUBBED_LOCAL_ENV

        # Ambient env var must not leak when target has no subdir.
        monkeypatch.setenv("AGENT_CONTAINERS_EXEC_SUBDIR", "stale/sub")
        plain = spawn_target.SpawnTarget(
            type="command",
            spawn_command=["agent-containers", "exec", "--stdio", "c1"],
            venue={
                "provider": "agent-containers",
                "transport": "driver-exec",
                "workspace_folder": "/workspaces/repo",
                "capabilities": {"driver_exec_subdir": True},
            },
        )
        with patch("agent_bridge.hosting_policy.require_target_hosting", new=AsyncMock()):
            _, plain_env = await transport.prepare_command_launch(plain)
        assert "AGENT_CONTAINERS_EXEC_SUBDIR" not in plain_env

        # Missing capability still fails closed in prepare_command_launch.
        stale_provider = spawn_target.SpawnTarget(
            type="command",
            spawn_command=["agent-containers", "exec", "--stdio", "c1"],
            venue={
                "provider": "agent-containers",
                "transport": "driver-exec",
                "workspace_folder": "/workspaces/repo",
                "capabilities": {},
            },
            subdir="sub/app",
        )
        with (
            patch("agent_bridge.hosting_policy.require_target_hosting", new=AsyncMock()),
            pytest.raises(RuntimeError, match="driver_exec_subdir"),
        ):
            await transport.prepare_command_launch(stale_provider)

    def test_session_isolation_readback_handles_oserror_and_runtime_error(
        self, tmp_path: Path,
    ) -> None:
        from unittest.mock import patch

        repo = tmp_path / "repo"
        repo.mkdir()
        target = spawn_target.SpawnTarget(
            type="local", cwd=str(repo), subdir="sub/app", plugin_policy="isolated",
        )
        for exc in (PermissionError("access denied"), RuntimeError("Symlink loop")):
            with patch(
                "agent_bridge.subtree_targeting.effective_session_cwd",
                side_effect=exc,
            ):
                assert subtree_targeting.session_isolation_readback(target) == {
                    "subdir": "sub/app",
                    "effective_cwd": None,
                    "plugin_policy": "isolated",
                }

    @pytest.mark.asyncio
    async def test_session_start_passes_effective_subtree_cwd_for_driver_exec(
        self, tmp_path: Path,
    ) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from agent_bridge.db import Database
        from agent_bridge.session_manager import SessionManager

        db = Database(str(tmp_path / "sessions.db"))
        mgr = SessionManager(db=db)
        target = spawn_target.SpawnTarget(
            type="command",
            cwd=".",
            user="dev",
            spawn_command=["agent-containers", "exec", "--stdio", "c1"],
            venue={
                "provider": "agent-containers",
                "transport": "driver-exec",
                "workspace_folder": "/workspaces/repo",
                "capabilities": {"driver_exec_subdir": True},
            },
            subdir="sub/app",
            plugin_policy="isolated",
        )
        captured_cwds: list[str] = []

        class _FakeClient:
            is_running = True
            pid = 4321

            def stderr_tail(self) -> str:
                return ""

            async def new_session(self, *, cwd: str, **_kwargs: object) -> str:
                captured_cwds.append(cwd)
                return "acp-driver-exec-1"

            async def stop(self) -> None:
                return None

            async def shutdown(self) -> None:
                return None

        fake_proc = SimpleNamespace(
            proc=SimpleNamespace(pid=4321, returncode=None),
            stop=AsyncMock(),
        )
        with (
            patch("agent_bridge.hosting_policy.require_target_hosting", new=AsyncMock()),
            patch("agent_bridge.session_manager.spawn", new=AsyncMock(return_value=fake_proc)),
            patch("agent_bridge.session_manager.AcpClient", return_value=_FakeClient()),
            patch("agent_bridge.session_start.start_client", new=AsyncMock()),
            patch("agent_bridge.session_start.prepare_session", new=AsyncMock()),
            patch("agent_bridge.session_start.hostable_locally", return_value=False),
        ):
            session = await mgr.start_session(
                target=target, agent_name="container:c1",
            )
        assert captured_cwds == ["/workspaces/repo/sub/app"]
        assert session.target.subdir == "sub/app"
        assert session.target.plugin_policy == "isolated"
        db.close()

    @pytest.mark.asyncio
    async def test_container_policy_checks_effective_subdir_and_denies_nested_checkout(
        self,
    ) -> None:
        from unittest.mock import patch
        from repository_policy import AgentHostingError
        from agent_bridge import hosting_policy

        target = spawn_target.SpawnTarget(
            type="command",
            cwd=".",
            user="dev",
            spawn_command=["agent-containers", "exec", "--stdio", "c1"],
            venue={
                "provider": "agent-containers",
                "transport": "driver-exec",
                "target_id": "container:c1",
                "instance_id": "cid-1",
                "workspace_folder": "/workspaces/repo",
                "provider_command": ["agent-containers"],
                "portable_receiving_policy": {"version": 1},
                "capabilities": {"driver_exec_subdir": True},
            },
            subdir="nested-denied",
            plugin_policy="isolated",
        )
        seen_policy_workspaces: list[str] = []
        seen_commands: list[list[str]] = []

        async def _fake_run_provider(
            cmd: list[str], **_kwargs: object,
        ) -> tuple[int, bytes, bytes]:
            seen_commands.append(cmd)
            if "inspect" in cmd:
                return 0, json.dumps([{"Id": "cid-1", "State": {"Running": True}}]).encode(), b""
            denied = {
                "version": 1,
                "allowed": False,
                "repository": "/workspaces/repo/nested-denied",
                "expose_agent": False,
                "sources": ["/workspaces/repo/nested-denied/.agent-worktrees/config.yaml"],
                "denied_by": ["expose_agent"],
            }
            return 0, json.dumps(denied).encode(), b""

        def _fake_policy_check(
            ws: str,
            op: str,
            metadata: dict[str, object],
            *,
            text_transport: bool = False,
            allow_shell_snapshot: bool = False,
            context: str | None = None,
        ) -> tuple[str, bytes]:
            seen_policy_workspaces.append(ws)
            return f"check {ws}", b"payload"

        with (
            patch(
                "agent_bridge.session_host.container_transport._run_provider",
                side_effect=_fake_run_provider,
            ),
            patch("agent_bridge.provider_hosting._policy_check", side_effect=_fake_policy_check),
            pytest.raises(AgentHostingError),
        ):
            await hosting_policy.require_target_hosting(target)

        assert seen_policy_workspaces == ["/workspaces/repo/nested-denied"]
        # Containment check and policy check share one provider exec invocation (no extra round trip).
        exec_cmds = [cmd for cmd in seen_commands if "exec" in cmd]
        assert len(exec_cmds) == 1
        assert "_ab_root=" in exec_cmds[0][-1]
        assert "check /workspaces/repo/nested-denied" in exec_cmds[0][-1]
