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

        assert Path(target.cwd or "") == sub.resolve()
        assert target.explicit_cwd is True
        assert target.subdir == "sub/app"
        assert target.plugin_policy == "isolated"
        assert target.local_plugin_preparation is False
        assert target.copilot_args == ["--allow-all", "--model", "fast"]
        assert target.static_plugin_args == {"base": ["--allow-all"], "automatic": []}

    def test_local_subdir_rejects_missing_directory(self, tmp_path: Path) -> None:
        wt = tmp_path / "wt"
        wt.mkdir()
        target = spawn_target.SpawnTarget(type="local", cwd=str(wt), explicit_cwd=True)
        with pytest.raises(ValueError, match="does not exist"):
            subtree_targeting.apply_to_spawn_target(target, subdir="sub/missing")

    def test_container_subdir_and_isolated_policy_roundtrip(self) -> None:
        target = spawn_target.SpawnTarget(
            type="command",
            container={"name": "dev-1", "workspace_folder": "/workspaces/repo"},
        )
        subtree_targeting.apply_to_spawn_target(target, subdir="sub/app", plugin_policy="isolated")

        assert target.container is not None
        assert target.container["workspace_folder"] == "/workspaces/repo/sub/app"
        assert target.container["plugin_policy"] == "isolated"
        raw = target.to_json()
        restored = spawn_target.SpawnTarget.from_json(raw)
        assert restored.subdir == "sub/app"
        assert restored.plugin_policy == "isolated"
        assert restored.container is not None
        assert restored.container["workspace_folder"] == "/workspaces/repo/sub/app"
        assert restored.container["plugin_policy"] == "isolated"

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
    async def test_prepare_venue_plugins_skips_transport_when_isolated(self) -> None:
        class _FailTransport:
            async def run(self, *_args: object, **_kwargs: object) -> tuple[int, str, str]:
                raise AssertionError("transport should not run for isolated plugin policy")

        dirs = await venue_plugins.prepare_venue_plugins(
            {"name": "c1", "repo": "example"},
            _FailTransport(),
            "/workspaces/repo/sub/app",
            plugin_policy="isolated",
        )
        assert dirs == []

    @pytest.mark.asyncio
    async def test_prepare_local_plugins_skips_when_isolated(self, tmp_path: Path) -> None:
        target = spawn_target.SpawnTarget(type="local", cwd=str(tmp_path), plugin_policy="isolated")
        ctx: dict[str, object] = {}
        result = await venue_plugins.prepare_local_plugins(target, str(tmp_path), {}, prepared_context=ctx)
        assert result is None
        assert ctx["applicable"] is False
        assert ctx["plugins"] == []


class TestCliArgs:
    def test_add_subtree_args_parses_flags(self) -> None:
        parser = argparse.ArgumentParser()
        subtree_targeting.add_subtree_args(parser)
        parsed = parser.parse_args(["--subdir", "sub/app", "--plugin-policy", "isolated"])
        assert parsed.subdir == "sub/app"
        assert parsed.plugin_policy == "isolated"
