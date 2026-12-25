"""Tests for ACP launch intent and Fusion flag safety in agent-bridge local launches."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_bridge import local_launch_arguments, transport
from agent_bridge.local_launch_arguments import append_local_launch_arguments
from agent_bridge.transport import SpawnTarget, _resolve_worktree, _resolve_worktree_remote

SETUP_SOURCE = Path(__file__).resolve().parents[2] / "agent-worktrees/scripts/default-setup.ps1"


@pytest.fixture(autouse=True)
def _setup_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    monkeypatch.setattr(local_launch_arguments, "_worktrees_setup_script", lambda: SETUP_SOURCE)


def _setup_command(native: list[str]) -> list[str]:
    return [
        "pwsh", "-NoProfile", "-File", str(SETUP_SOURCE),
        "-ExecutionDirectory", r"C:\workspace",
        "-NativeArgumentsJson", json.dumps({"args": native}),
    ]


@pytest.mark.parametrize(
    "native",
    [
        ["--model", "auto", "--fusion-tier", "high", "--experimental"],
        ["--model", "auto", "--fusion-tier=max", "--experimental"],
        ["--name", "--fusion-tier", "--fusion-tier", "high", "--", "--fusion-tier", "literal"],
    ],
)
def test_append_reports_clear_conflict_when_envelope_contains_fusion_tier(
    native: list[str],
) -> None:
    with pytest.raises(RuntimeError, match="Incompatible '--fusion-tier' option"):
        append_local_launch_arguments(_setup_command(native), ["--acp", "--stdio"])


@pytest.mark.parametrize(
    "caller_args",
    [
        ["--acp", "--stdio", "--fusion-tier", "high"],
        ["--acp", "--stdio", "--fusion-tier=max"],
        ["--fusion-tier", "high", "--acp", "--stdio"],
    ],
)
def test_append_reports_clear_conflict_when_caller_arguments_contain_fusion_tier(
    caller_args: list[str],
) -> None:
    with pytest.raises(RuntimeError, match="Incompatible '--fusion-tier' option"):
        append_local_launch_arguments(_setup_command(["--experimental"]), caller_args)


def test_append_allows_literal_fusion_tier_in_caller_arguments() -> None:
    result = append_local_launch_arguments(
        _setup_command(["--experimental"]),
        ["--acp", "--stdio", "--name", "--fusion-tier", "--", "--fusion-tier", "literal"],
    )
    assert json.loads(result[-1]) == {
        "args": [
            "--experimental", "--acp", "--stdio",
            "--name", "--fusion-tier", "--", "--fusion-tier", "literal",
        ]
    }


def test_append_allows_literal_fusion_tier_values_and_post_terminator_data() -> None:
    native = ["--name", "--fusion-tier", "--experimental", "--", "--fusion-tier", "literal"]
    result = append_local_launch_arguments(
        _setup_command(native),
        ["--acp", "--stdio", "--model", "explicit-model"],
    )
    assert json.loads(result[-1]) == {
        "args": [
            "--name", "--fusion-tier", "--experimental",
            "--acp", "--stdio", "--model", "explicit-model",
            "--", "--fusion-tier", "literal",
        ]
    }


@pytest.mark.parametrize(
    "additions",
    [
        ["--stdio"],
        ["--name", "--acp"],
        ["--", "--acp"],
    ],
)
def test_append_preserves_fusion_tier_when_acp_option_is_not_added(
    additions: list[str],
) -> None:
    native = ["--model", "auto", "--fusion-tier", "high"]
    result = append_local_launch_arguments(_setup_command(native), additions)
    assert json.loads(result[-1]) == {"args": [*native, *additions]}


def test_append_rejects_dangling_fusion_tier_before_acp_conflict_check() -> None:
    with pytest.raises(RuntimeError, match="--fusion-tier requires a value"):
        append_local_launch_arguments(_setup_command(["--fusion-tier"]), ["--acp", "--stdio"])


@pytest.mark.asyncio
async def test_local_existing_worktree_resolve_passes_bridge_and_retries_legacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(transport, "_agent_worktrees_launch_prefix", lambda: ["owner-command"])
    plan = {"launch": {"worktree_id": "wt-1", "work_dir": "/d", "cmd": ["copilot"]}}
    target = SpawnTarget(
        type="local",
        project="proj",
        worktree_id="wt-1",
        native_resume_id="native-original",
        caller_owner_ref="host/proj/caller",
    )
    first = MagicMock(returncode=2)
    first.communicate = AsyncMock(return_value=(b"", b"unrecognized arguments: --bridge"))
    second = MagicMock(returncode=0)
    second.communicate = AsyncMock(return_value=(json.dumps(plan).encode(), b""))
    calls: list[tuple[str, ...]] = []

    async def fake_exec(*argv: str, **_kw: Any) -> MagicMock:
        calls.append(argv)
        return first if len(calls) == 1 else second

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        out = await _resolve_worktree(target, {})

    assert out == plan
    assert len(calls) == 2
    assert "--worktree-id" in calls[0] and "--bridge" in calls[0]
    assert "--native-resume-session" in calls[0]
    assert "--bridge" not in calls[1]
    assert "--native-resume-session" in calls[1]


@pytest.mark.asyncio
async def test_remote_existing_worktree_resolve_omits_bridge_flag() -> None:
    plan = {"launch": {"worktree_id": "wt-1", "work_dir": "/d"}}
    target = SpawnTarget(
        type="ssh",
        host="remote-host",
        project="proj",
        worktree_id="wt-1",
        native_resume_id="native-original",
    )
    manager = SimpleNamespace(
        exec_command=AsyncMock(return_value=SimpleNamespace(
            timed_out=False, exit_code=0, stdout=json.dumps(plan), stderr="",
        )),
    )
    out = await _resolve_worktree_remote(manager, target)
    assert out == plan
    assert manager.exec_command.await_count == 1
    cmd = cast(str, manager.exec_command.await_args_list[0].args[1])
    assert "--worktree-id wt-1" in cmd
    assert "--native-resume-session native-original" in cmd
    assert "--bridge" not in cmd


@pytest.mark.skipif(os.name != "nt", reason="Windows Worktrees envelope producer+consumer path")
@pytest.mark.asyncio
async def test_end_to_end_native_resume_producer_and_bridge_resolver_omit_fusion_tier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(
        json.dumps({
            "model": "auto",
            "effortLevel": "high",
            "fusionTier": "high",
            "contextTier": "long_context",
        }),
        encoding="utf-8",
    )
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.syspath_prepend(str(SETUP_SOURCE.parents[1] / "src"))
    for library in ("lazy-cli-dispatch", "work-coalescing-singleton"):
        monkeypatch.syspath_prepend(str(SETUP_SOURCE.parents[3] / "libs" / library / "src"))

    from agent_worktrees import __main__ as owner
    from agent_worktrees import config, copilot_launch_prefs, installer
    from agent_worktrees.session_model_state import SessionModelSelection

    monkeypatch.setattr(getattr(copilot_launch_prefs, "Path"), "home", classmethod(lambda cls: home))
    monkeypatch.setattr(installer, "install_dir", lambda: SETUP_SOURCE.parents[1])
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    settings = config.Config(
        srcroot=str(tmp_path),
        machine="test",
        platform="windows",
        repo_name="example",
        repos={"example": config.RepoConfig(
            anchor=str(tmp_path / "anchor"), worktree_root=str(tmp_path / "worktrees"),
        )},
    )
    cmd = owner._build_launch_cmd(
        settings,
        cast(Any, SimpleNamespace(
            recovery=True,
            copilot_args=[],
            native_resume_session="original-head",
            bridge=True,
            json=True,
        )),
        str(workspace),
        preflight=cast(Any, SimpleNamespace(error=None, config_root_path=None)),
        resume_session="original-head",
        session_model=SessionModelSelection(model="auto", fusion_tier="high"),
    )
    target = SpawnTarget(
        type="local",
        project="example",
        worktree_id="wt-example",
        native_resume_id="original-head",
        copilot_args=["--no-auto-update"],
    )
    monkeypatch.setattr(
        transport,
        "_resolve_worktree",
        AsyncMock(return_value={"launch": {
            "cmd": cmd, "work_dir": str(workspace), "worktree_id": "wt-example", "env": {},
        }}),
    )
    args, cwd, _env = await transport.resolve_local_launch(target)
    assert cwd == str(workspace)
    payload = json.loads(args[args.index("-NativeArgumentsJson") + 1])
    assert "--fusion-tier" not in payload["args"]
    assert "--model" not in payload["args"]
    assert "--reasoning-effort" not in payload["args"]
    assert payload["args"] == [
        "--experimental", "--context", "long_context", "--acp", "--stdio", "--no-auto-update",
    ]
