"""Elevated local launches prepare plugins; spawned children keep Windows name casing."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from plugin_resolve.registration import atomic_json
from test_local_plugin_preparation import checkout as _checkout
from test_local_plugin_preparation import marketplace as _marketplace
from test_local_plugin_preparation import target_for as _target_for

from agent_bridge import elevated, hosting_policy, privileged_plugins, transport, venue_plugins
from agent_bridge.admin_resolver import AdminResolver
from agent_bridge.spawn_target import SpawnTarget

# The shared fixture helpers are untyped; bind them as Any for strict callers.
checkout: Any = _checkout
marketplace: Any = _marketplace
target_for: Any = _target_for
_PLUGIN_ARGS = {"base": [], "automatic": ["--plugin-dir", "p"]}


@pytest.fixture(autouse=True)
def isolated_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("COPILOT_HOME", str(home / ".copilot"))
    monkeypatch.setattr("agent_bridge.related_plugins.control_plane_anchors", lambda: [])


async def _allow(*_args: object, **_kwargs: object) -> None:
    return None


def _already_elevated_admin(monkeypatch: pytest.MonkeyPatch, static: SpawnTarget) -> AdminResolver:
    monkeypatch.setattr(elevated, "relay_applicable", lambda _required: False)
    monkeypatch.setattr(hosting_policy, "require_target_hosting", _allow)
    parent: Any = SimpleNamespace(_resolve_static=lambda _name: static)
    resolver = AdminResolver(parent)
    resolver._platform = "windows"
    return resolver


@pytest.mark.parametrize(("backing", "plugin_args", "prepared"), [
    ("project", _PLUGIN_ARGS, True),
    # A Git cwd alone names no registered project, so it has no related plugins to prepare.
    ("git-cwd", _PLUGIN_ARGS, False),
    ("plain-cwd", _PLUGIN_ARGS, False),
    ("project", None, False),
])
def test_already_elevated_windows_admin_target_prepares_only_project_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backing: str, plugin_args: Any, prepared: bool,
) -> None:
    work = tmp_path / "work"
    if backing == "git-cwd":
        checkout(work)
    else:
        work.mkdir()
    static = SpawnTarget(
        type="local", project="sample-project" if backing == "project" else None, cwd=str(work),
        static_plugin_args=plugin_args,
    )

    target = asyncio.run(_already_elevated_admin(monkeypatch, static).resolve("sample"))

    assert target.elevated is True
    assert target.local_plugin_preparation is prepared
    if backing == "git-cwd":
        exe = str(tmp_path / "copilot.exe")
        monkeypatch.setattr(transport, "_find_copilot", lambda *_args, **_kwargs: exe)
        monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda _path: None)
        monkeypatch.setattr(venue_plugins, "prepare_local_plugins", AsyncMock(
            side_effect=AssertionError("projectless git-cwd must not prepare plugins"),
        ))
        cmd, cwd, _env = asyncio.run(transport.resolve_local_launch(target))
        assert (cmd[0], cwd) == (exe, str(work))
        assert target.prepared_plugins is None


def _contribute(tmp_path: Path, origin: str, allow_missing: bool) -> tuple[Path | None, str]:
    """A controller-local or user-installed plugin ships related.yaml naming an absent plugin."""
    controller: Path | None = None
    if origin == "controller":
        controller = tmp_path / "controller"
        payload = marketplace(controller)
        settings = controller / ".github" / "copilot" / "settings.json"
        atomic_json(settings, {**json.loads(settings.read_text()), "enabledPlugins": {"sample@local": True}})
        absent = "absent@local"
    else:
        copilot_home = Path(os.environ["COPILOT_HOME"])
        payload = copilot_home / "installed-plugins" / "catalog" / "contrib"
        payload.mkdir(parents=True)
        atomic_json(payload / "plugin.json", {"name": "contrib"})
        atomic_json(copilot_home / "settings.json", {"enabledPlugins": {"contrib@catalog": True}})
        absent = "absent@catalog"
    (payload / ".agent-worktrees").mkdir()
    (payload / ".agent-worktrees" / "related.yaml").write_text(
        "related:\n  sample-project:\n    plugins:\n"
        f"      - {{source: {absent}, allow_missing: {str(allow_missing).lower()}}}\n",
        encoding="utf-8",
    )
    return controller, absent


@pytest.mark.parametrize("allow_missing", [True, False])
@pytest.mark.parametrize("origin", ["controller", "user"])
@pytest.mark.parametrize("route", ["direct", "relay"])
def test_elevated_launch_honors_plugin_contributed_allow_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, origin: str, allow_missing: bool,
) -> None:
    root = checkout(tmp_path / "allocated")
    controller, absent = _contribute(tmp_path, origin, allow_missing)
    if route == "direct":
        monkeypatch.setattr(venue_plugins, "resolve_controller_cwd", AsyncMock(
            return_value=str(controller) if controller else None,
        ))
        static = replace(target_for(root, controller), local_plugin_preparation=False)
        target = asyncio.run(_already_elevated_admin(monkeypatch, static).resolve("sample"))
        assert target.local_plugin_preparation is True
    else:
        monkeypatch.setattr(elevated, "is_process_elevated", lambda: True)
        monkeypatch.setattr(elevated, "is_subdaemon", lambda: True)
        monkeypatch.setattr(venue_plugins, "resolve_controller_cwd", AsyncMock(side_effect=AssertionError(
            "the receiver uses the bound controller source",
        )))
        target = target_for(root)
        target.elevated = True
        target = privileged_plugins.apply_context(target, privileged_plugins.PrivilegedContext(
            version=1, agent="worker", controller_cwd=str(controller) if controller else None,
            controller_origin="explicit" if controller else "affinity",
        ))
    requests: list[Any] = []

    def prepare(request: Any, **_kwargs: Any) -> dict[str, str]:
        requests.append(request)
        return {}

    monkeypatch.setattr("plugin_resolve.preparation.prepare", prepare)
    run = venue_plugins.prepare_local_plugins(target, str(root), dict(os.environ))
    if origin == "user":
        # No checkout declares the user plugin's marketplace, so the target installs it.
        assert asyncio.run(run) == []
        [item] = [item for item in requests[0]["plugins"] if item["source"] == absent]
        assert item["resolve_on_target"] is True
        assert item.get("allow_missing", False) is allow_missing
    elif allow_missing:
        assert asyncio.run(run) == []
        assert len(requests) == 1
    else:
        with pytest.raises(ValueError, match=f"Required local plugin is absent: {absent}"):
            asyncio.run(run)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows environment name casing")
@pytest.mark.parametrize("spawn", ["spawn_local", "spawn_raw"])
def test_spawned_child_receives_standard_system_root_casing(
    monkeypatch: pytest.MonkeyPatch, spawn: str,
) -> None:
    upper = {"SYSTEMROOT": r"C:\Windows"}
    seen: dict[str, str] = {}

    async def local_launch(*_args: object, **_kwargs: object) -> tuple[list[str], None, dict[str, str]]:
        return ["child"], None, upper

    async def command_launch(*_args: object) -> tuple[list[str], dict[str, str]]:
        return ["child"], upper

    async def capture(*_args: object, **kwargs: Any) -> None:
        seen.update(kwargs["env"])
        raise RuntimeError("captured")

    monkeypatch.setattr(transport, "resolve_local_launch", local_launch)
    monkeypatch.setattr(transport, "prepare_command_launch", command_launch)
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda _path: None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)

    with pytest.raises(RuntimeError, match="captured"):
        asyncio.run(getattr(transport, spawn)(SpawnTarget(type="command", spawn_command=["child"])))

    assert seen == {"SystemRoot": r"C:\Windows"}
