"""Tests that ACP producer launch intent suppresses incompatible ambient preferences."""

from __future__ import annotations

import argparse
import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import config as cfg
from agent_worktrees import copilot_launch_prefs as launch_prefs
from agent_worktrees import resolve_cli, sessions, tracking
from agent_worktrees.launch_preflight import LaunchPreflight
from agent_worktrees.session_model_state import SessionModelSelection


def _write_fusion_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True, exist_ok=True)
    (home / ".copilot" / "settings.json").write_text(
        json.dumps({
            "model": "auto",
            "effortLevel": "medium",
            "fusionTier": "high",
            "contextTier": "long_context",
        }),
        encoding="utf-8",
    )
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(getattr(launch_prefs, "Path"), "home", classmethod(lambda cls: home))
    return home


def _native_args(cmd: list[str]) -> list[str]:
    if "-NativeArgumentsJson" in cmd:
        raw = cmd[cmd.index("-NativeArgumentsJson") + 1]
        payload = json.loads(raw)
        assert isinstance(payload, dict)
        args = payload["args"]
        assert isinstance(args, list)
        return [str(item) for item in args]
    return list(cmd)


def _normalized_config(tmp_path: Path, platform_name: str) -> cfg.Config:
    plat = "windows" if platform_name == "Windows" else "linux"
    return cfg.Config(
        srcroot=str(tmp_path),
        machine="test",
        platform=plat,
        repo_name="example",
        repos={
            "example": cfg.RepoConfig(
                anchor=str(tmp_path / "anchor"),
                worktree_root=str(tmp_path / "worktrees"),
            )
        },
    )


@pytest.mark.parametrize("platform_name", ["Windows", "Linux"])
@pytest.mark.parametrize("intent", ["native-resume", "bridge", "acp-kwarg"])
def test_acp_launch_intent_suppresses_fusion_and_ambient_prefs_while_keeping_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform_name: str,
    intent: str,
) -> None:
    _write_fusion_settings(tmp_path, monkeypatch)
    monkeypatch.setattr(m.platform, "system", lambda: platform_name)
    workspace = tmp_path / "worktrees" / "wt-1"
    workspace.mkdir(parents=True)
    args = argparse.Namespace(
        copilot_args=["--model", "explicit-caller-model"],
        recovery=True,
        native_resume_session="retained-head" if intent == "native-resume" else None,
        bridge=(intent == "bridge"),
        json=(intent == "bridge"),
    )
    persisted = SessionModelSelection(
        model="auto",
        fusion_tier="high",
        context_tier="long_context",
    )
    cmd = m._build_launch_cmd(
        _normalized_config(tmp_path, platform_name),
        args,
        str(workspace),
        preflight=LaunchPreflight(),
        resume_session="retained-head" if intent == "native-resume" else None,
        session_model=persisted,
        acp=(intent == "acp-kwarg"),
    )
    if platform_name == "Windows":
        assert "-ExecutionDirectory" in cmd
        assert "-NativeArgumentsJson" in cmd
    else:
        assert "--execution-directory" in cmd
    native = _native_args(cmd)
    assert "--fusion-tier" not in native
    assert "--reasoning-effort" not in native
    assert native[native.index("--context") + 1] == "long_context"
    assert "--allow-all" not in native
    assert "--experimental" in native
    assert native.count("--model") == 1
    assert native[native.index("--model") + 1] == "explicit-caller-model"


@pytest.mark.parametrize("platform_name", ["Windows", "Linux"])
def test_fresh_non_acp_launch_still_forwards_fusion_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform_name: str,
) -> None:
    _write_fusion_settings(tmp_path, monkeypatch)
    monkeypatch.setattr(m.platform, "system", lambda: platform_name)
    workspace = tmp_path / "worktrees" / "wt-fresh"
    workspace.mkdir(parents=True)
    args = argparse.Namespace(copilot_args=[], recovery=True, bridge=False)
    cmd = m._build_launch_cmd(
        _normalized_config(tmp_path, platform_name),
        args,
        str(workspace),
        preflight=LaunchPreflight(),
    )
    native = _native_args(cmd)
    assert "--allow-all" in native
    assert "--experimental" in native
    assert native[native.index("--model") + 1] == "auto"
    assert native[native.index("--fusion-tier") + 1] == "high"
    assert native[native.index("--context") + 1] == "long_context"


def test_resolve_json_native_resume_preview_omits_fusion_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_fusion_settings(tmp_path, monkeypatch)
    anchor = tmp_path / "anchor"
    workspace = tmp_path / "worktrees" / "wt-retained"
    tracking_dir = tmp_path / "tracking"
    anchor.mkdir(parents=True)
    workspace.mkdir(parents=True)
    tracking_dir.mkdir(parents=True)
    yaml_path = tracking_dir / "wt-retained.yaml"
    yaml_path.write_text("worktree_id: wt-retained\n", encoding="utf-8")

    record = tracking.WorktreeRecord(
        worktree_id="wt-retained",
        branch="worktree/wt-retained",
        worktree_path=str(workspace),
        repo="example",
        machine="test",
        platform="windows",
        started_at="2026-12-01T00:00:00Z",
        last_resumed_at="2026-12-01T00:00:00Z",
        resume_count=1,
        title="",
        status="active",
        completed_at=None,
        model_selection=SessionModelSelection(
            model="auto",
            fusion_tier="high",
            context_tier="long_context",
        ),
        sessions=[
            tracking.SessionEntry(
                session_id="native-original",
                started_at="2026-12-01T00:00:00Z",
                model_selection=SessionModelSelection(
                    model="auto",
                    fusion_tier="high",
                    context_tier="long_context",
                ),
            ),
        ],
    )
    record._loaded_from = yaml_path
    config = dataclasses.replace(_normalized_config(tmp_path, "Windows"), platform="windows")
    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    monkeypatch.setattr(cfg, "load_config", lambda **_kw: config)
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tracking_dir)
    monkeypatch.setattr(cfg, "peek_base_repo", lambda: False)
    monkeypatch.setattr(resolve_cli, "_select_target", lambda state, c: (c, True))
    monkeypatch.setattr(resolve_cli, "_relocate_active_project_for_worktree", lambda _wid: False)
    monkeypatch.setattr("agent_worktrees.worktree_identity._resolve_worktree_id", lambda wid: wid)
    monkeypatch.setattr(tracking, "load_record", lambda _p: record)
    monkeypatch.setattr("agent_worktrees.checkout_hydration_auto.json_entry_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(resolve_cli, "_preflight_launch", lambda *_a, **_kw: LaunchPreflight())
    monkeypatch.setattr("agent_worktrees.execution_spaces.require_record_mutation", lambda *_a, **_kw: None)
    monkeypatch.setattr(sessions, "verify_worktree_active", lambda _r: sessions.LiveVerdict())
    monkeypatch.setattr(resolve_cli, "seed_for_attempt", lambda *_a, **_kw: None)
    monkeypatch.setattr(resolve_cli, "_build_env", lambda *_a, **_kw: {})
    monkeypatch.setattr(resolve_cli, "_repo_session_env", lambda *_a, **_kw: {})
    monkeypatch.setattr(resolve_cli, "native_resume_correlation", lambda *_a, **_kw: None)

    args = argparse.Namespace(
        json=True,
        dry_run=True,
        no_resume=True,
        no_mux=True,
        worktree_id="wt-retained",
        native_resume_session="native-original",
        bridge=False,
        new_worktree=False,
        auto=False,
        base=False,
        bare_resume=False,
        restore=False,
        recovery=True,
        machine=None,
        environment=None,
        profile=None,
        codename=None,
        seed=None,
        seed_id=None,
        preserve_seed_id=None,
        copilot_args=[],
    )
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr("agent_worktrees.output._json_output", emitted.append)
    rc = resolve_cli.cmd_resolve(args)
    assert rc == 0
    assert len(emitted) == 1
    launch = cast(dict[str, Any], emitted[0]["launch"])
    cmd = cast(list[str], launch["cmd"])
    assert "-NativeArgumentsJson" in cmd
    native = _native_args(cmd)
    assert "--fusion-tier" not in native
    assert "--model" not in native
    assert "--reasoning-effort" not in native
    assert native[native.index("--context") + 1] == "long_context"
    assert "--allow-all" not in native
    assert "--experimental" in native


def test_resolve_noninteractive_native_resume_preview_omits_fusion_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import resolve_launch_cli

    _write_fusion_settings(tmp_path, monkeypatch)
    workspace = tmp_path / "worktrees" / "wt-retained"
    tracking_dir = tmp_path / "tracking"
    workspace.mkdir(parents=True)
    tracking_dir.mkdir(parents=True)
    yaml_path = tracking_dir / "wt-retained.yaml"
    yaml_path.write_text("worktree_id: wt-retained\n", encoding="utf-8")
    record = tracking.WorktreeRecord(
        worktree_id="wt-retained",
        branch="worktree/wt-retained",
        worktree_path=str(workspace),
        repo="example",
        machine="test",
        platform="windows",
        started_at="2026-12-01T00:00:00Z",
        last_resumed_at="2026-12-01T00:00:00Z",
        resume_count=1,
        title="",
        status="active",
        completed_at=None,
        model_selection=SessionModelSelection(model="auto", fusion_tier="high"),
    )
    record._loaded_from = yaml_path
    config = dataclasses.replace(_normalized_config(tmp_path, "Windows"), platform="windows")
    captured: list[list[str]] = []
    real_build = m._build_launch_cmd

    def spy_build(*a: Any, **kw: Any) -> list[str]:
        built = real_build(*a, **kw)
        captured.append(built)
        return built

    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    monkeypatch.setattr(m, "_build_launch_cmd", spy_build)
    monkeypatch.setattr(resolve_launch_cli, "_preflight_launch", lambda *_a, **_kw: LaunchPreflight())
    monkeypatch.setattr("agent_worktrees.execution_spaces.require_record_mutation", lambda *_a, **_kw: None)
    monkeypatch.setattr("agent_worktrees.checkout_hydration_auto.entry_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(resolve_launch_cli, "seed_for_attempt", lambda *_a, **_kw: None)
    monkeypatch.setattr(resolve_launch_cli, "_build_env", lambda *_a, **_kw: {})
    monkeypatch.setattr(resolve_launch_cli, "_repo_session_env", lambda *_a, **_kw: {})
    monkeypatch.setattr(resolve_launch_cli, "native_resume_correlation", lambda *_a, **_kw: None)
    monkeypatch.setattr(resolve_launch_cli, "_emit_plan", lambda _plan: None)

    args = argparse.Namespace(
        json=False,
        dry_run=True,
        no_resume=True,
        no_mux=True,
        worktree_id="wt-retained",
        native_resume_session="native-original",
        bridge=False,
        base=False,
        bare_resume=False,
        restore=False,
        recovery=True,
        profile=None,
        seed=None,
        seed_id=None,
        preserve_seed_id=None,
        copilot_args=[],
    )
    rc = resolve_launch_cli._resolve_resume(record, config, args)
    assert rc == 0
    assert len(captured) == 1
    native = _native_args(captured[0])
    assert "--fusion-tier" not in native
    assert "--model" not in native
    assert "--allow-all" not in native
    assert "--experimental" in native


@pytest.mark.parametrize(
    ("bridge", "copilot_args", "template", "profile_args", "expected_kind", "expected_interface"),
    [
        (True, [], None, [], "bridge", "cli"),
        (True, ["--acp", "--stdio"], None, [], "bridge", "acp"),
        (True, ["--prompt", "--acp"], None, [], "bridge", "cli"),
        (True, [], ["copilot", "--acp", "--stdio"], [], "bridge", "acp"),
        (True, ["--acp", "--stdio"], ["bash", "-c", 'exec copilot "$@"'], [], "bridge", "acp"),
        (True, [], None, ["--acp", "--stdio"], "bridge", "acp"),
        (False, [], None, [], "session", None),
    ],
)
def test_resolve_non_json_new_forwards_bridge_kind_to_worktree_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bridge: bool,
    copilot_args: list[str],
    template: list[str] | None,
    profile_args: list[str],
    expected_kind: str,
    expected_interface: str | None,
) -> None:
    from agent_worktrees import resolve_launch_cli

    config = _normalized_config(tmp_path, "Linux")
    if template is not None:
        config.repos["example"] = dataclasses.replace(
            config.default_repo, launch={"linux": template},
        )
    profile = (
        cfg.CopilotProfile(name="acp-profile", label="ACP Profile", copilot_args=profile_args)
        if profile_args else None
    )
    captured: list[tuple[str, str | None]] = []

    def fake_create(
        _config: cfg.Config,
        *,
        kind: str = "session",
        interface: str | None = None,
        **_kwargs: Any,
    ) -> dict[str, object]:
        captured.append((kind, interface))
        return {"launch": {"work_dir": str(tmp_path / "worktrees" / "wt-new"), "cmd": ["copilot"]}}

    monkeypatch.setattr(resolve_launch_cli, "_preflight_launch", lambda *_a, **_kw: LaunchPreflight())
    monkeypatch.setattr(resolve_launch_cli, "_create_worktree_core", fake_create)
    monkeypatch.setattr(resolve_launch_cli, "_emit_plan", lambda _plan: None)
    monkeypatch.setattr(
        "agent_worktrees.creation_identity.new_machine_identity",
        lambda _cfg, _mode: SimpleNamespace(machine="test", environment="linux"),
    )
    monkeypatch.setattr(
        resolve_launch_cli,
        "prospective_session_worktree_id",
        lambda _ident, _ts, _suffix: "wt-new",
    )

    args = argparse.Namespace(
        dry_run=False,
        no_mux=True,
        bridge=bridge,
        recovery=False,
        parent_session=None,
        caller_worktree=None,
        owner_ref=None,
        seed=None,
        defer_projections=False,
        copilot_args=copilot_args,
    )
    assert resolve_launch_cli._resolve_new(config, args, profile=profile) == 0
    assert captured == [(expected_kind, expected_interface)]


def test_resolve_json_new_bridge_plan_excludes_fusion_flags_from_windows_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import worktree_creation

    _write_fusion_settings(tmp_path, monkeypatch)
    anchor = tmp_path / "anchor"
    worktrees_root = tmp_path / "worktrees"
    tracking_dir = tmp_path / "tracking"
    anchor.mkdir(parents=True)
    worktrees_root.mkdir(parents=True)
    tracking_dir.mkdir(parents=True)

    config = dataclasses.replace(_normalized_config(tmp_path, "Windows"), platform="windows")
    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    monkeypatch.setattr(cfg, "load_config", lambda **_kw: config)
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tracking_dir)
    monkeypatch.setattr(cfg, "peek_base_repo", lambda: False)
    monkeypatch.setattr(resolve_cli, "_select_target", lambda state, c: (c, True))
    monkeypatch.setattr(m, "_preflight_launch", lambda *_a, **_kw: LaunchPreflight())
    monkeypatch.setattr(m, "_paired_knowledge_allocation_preflight", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        m,
        "_prepare_worktree_source",
        lambda *_a, **_kw: SimpleNamespace(start_point="HEAD"),
    )
    monkeypatch.setattr(m, "_build_env", lambda *_a, **_kw: {})
    monkeypatch.setattr(m, "_repo_session_env", lambda *_a, **_kw: {})
    monkeypatch.setattr(
        "agent_worktrees.creation_identity.new_machine_identity",
        lambda _cfg, _mode: SimpleNamespace(
            machine="test", execution_machine="test", environment="windows",
        ),
    )
    monkeypatch.setattr(
        "agent_worktrees.worktree_creation.require_same_machine_identity",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "agent_worktrees.codename_tracking.check_allocation_policy",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "agent_worktrees.session_id_allocation.codename_for",
        lambda *_a, **_kw: "steady-anvil",
    )
    monkeypatch.setattr(
        "agent_worktrees.paired_allocation_location.reserve",
        lambda *_a, **_kw: None,
    )

    def fake_create_wt(_anchor: str, wt_path: str, *_a: Any, **_kw: Any) -> None:
        Path(wt_path).mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr("agent_worktrees.git_ops.create_worktree", fake_create_wt)
    monkeypatch.setattr("agent_worktrees.agent_policy.require", lambda *_a, **_kw: None)
    monkeypatch.setattr("agent_worktrees.permissions.clone_permissions", lambda *_a, **_kw: False)
    monkeypatch.setattr("agent_worktrees.permissions.ensure_trusted_folder", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        "agent_worktrees.permissions.ensure_extension_permission_approvals",
        lambda *_a, **_kw: False,
    )
    monkeypatch.setattr(
        "agent_worktrees.promoted_footprint_overlay.sync_checkout_overlay",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "agent_worktrees.local_cache_refresh.prepare_tool_roster",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "agent_worktrees.local_cache_refresh.prepare_admitted_launch",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "agent_worktrees.application_admission.require_received_applications",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(worktree_creation, "_complete_created_pair", lambda *_a, **_kw: True)
    monkeypatch.setattr("agent_worktrees.activity.log_event", lambda *_a, **_kw: None)

    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr("agent_worktrees.output._json_output", emitted.append)

    args = argparse.Namespace(
        json=True,
        dry_run=False,
        no_resume=True,
        no_mux=True,
        new_worktree=True,
        bridge=True,
        worktree_id=None,
        native_resume_session=None,
        auto=False,
        base=False,
        bare_resume=False,
        restore=False,
        recovery=True,
        machine=None,
        environment=None,
        profile=None,
        codename=None,
        parent_session=None,
        caller_worktree=None,
        owner_ref=None,
        seed=None,
        seed_id=None,
        preserve_seed_id=None,
        defer_projections=True,
        copilot_args=[],
    )
    assert resolve_cli.cmd_resolve(args) == 0
    assert len(emitted) == 1
    launch = cast(dict[str, Any], emitted[0]["launch"])
    cmd = cast(list[str], launch["cmd"])
    assert "-NativeArgumentsJson" in cmd
    native = _native_args(cmd)
    assert "--fusion-tier" not in native
    assert "--model" not in native
    assert "--reasoning-effort" not in native
    assert "--allow-all" not in native
    assert "--experimental" in native
    assert native[native.index("--context") + 1] == "long_context"


@pytest.mark.parametrize("platform_name", ["Windows", "Linux"])
def test_non_json_bridge_direct_launch_preserves_normal_cli_preferences(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform_name: str,
) -> None:
    _write_fusion_settings(tmp_path, monkeypatch)
    monkeypatch.setattr(m.platform, "system", lambda: platform_name)
    workspace = tmp_path / "worktrees" / "wt-direct-bridge"
    workspace.mkdir(parents=True)
    args = argparse.Namespace(copilot_args=[], recovery=True, bridge=True, json=False)
    cmd = m._build_launch_cmd(
        _normalized_config(tmp_path, platform_name),
        args,
        str(workspace),
        preflight=LaunchPreflight(),
    )
    native = _native_args(cmd)
    assert "--allow-all" in native
    assert "--experimental" in native
    assert native[native.index("--model") + 1] == "auto"
    assert native[native.index("--reasoning-effort") + 1] == "medium"
    assert native[native.index("--fusion-tier") + 1] == "high"
    assert native[native.index("--context") + 1] == "long_context"


@pytest.mark.parametrize("script", ['exec copilot "$@"', "copilot"])
def test_bash_forwarding_template_without_command_name_preserves_acp_arguments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: str,
) -> None:
    _write_fusion_settings(tmp_path, monkeypatch)
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    config = _normalized_config(tmp_path, "Linux")
    config.repos["example"] = dataclasses.replace(
        config.default_repo, launch={"linux": ["bash", "-c", script]},
    )
    args = argparse.Namespace(copilot_args=["--acp", "--stdio"], recovery=False, bridge=True, json=False)
    cmd = m._build_launch_cmd(config, args, str(tmp_path / "worktrees" / "wt-bash"), preflight=LaunchPreflight())
    inner = cmd[cmd.index("--") + 1:]
    assert inner == ["bash", "-c", 'exec copilot "$@"', "copilot", "--acp", "--stdio", "--experimental"]


@pytest.mark.parametrize(
    ("template", "expected_prefix"),
    [
        (
            ["bash", "-lc", 'export EXAMPLE=1; exec copilot "$@"', "custom-name"],
            ["bash", "-lc", 'export EXAMPLE=1; exec copilot "$@"', "custom-name"],
        ),
        (
            ["bash", "-lc", 'export EXAMPLE=1; exec copilot "$@"'],
            ["bash", "-lc", 'export EXAMPLE=1; exec copilot "$@"', "copilot"],
        ),
        (
            ["bash", "-lc", 'exec copilot "$0" "$@"'],
            ["bash", "-lc", 'exec copilot "$0" "$@"'],
        ),
        (
            ["bash", "-lc", 'exec copilot "${{0}}" "$@"'],
            ["bash", "-lc", 'exec copilot "${0}" "$@"'],
        ),
    ],
)
def test_custom_bash_acp_template_with_command_name_is_preserved_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    template: list[str],
    expected_prefix: list[str],
) -> None:
    _write_fusion_settings(tmp_path, monkeypatch)
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    config = _normalized_config(tmp_path, "Linux")
    config.repos["example"] = dataclasses.replace(
        config.default_repo, launch={"linux": template},
    )
    args = argparse.Namespace(copilot_args=["--acp", "--stdio"], recovery=False, bridge=True, json=False)
    cmd = m._build_launch_cmd(config, args, str(tmp_path / "worktrees" / "wt-custom"), preflight=LaunchPreflight())
    inner = cmd[cmd.index("--") + 1:]
    assert inner == [*expected_prefix, "--acp", "--stdio", "--experimental"]


def test_json_bridge_existing_cli_worktree_skips_automatic_profile_assignment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import profile_assignment, resolve_launch_cli

    profile = cfg.CopilotProfile(
        name="fusion-profile",
        label="Fusion",
        copilot_args=["--model", "auto", "--fusion-tier", "high"],
    )
    policy = cfg.ProfileAssignmentPolicy(
        name="default",
        profiles=("fusion-profile",),
        eligible_lanes=("new",),
        armed=True,
    )
    config = dataclasses.replace(
        _normalized_config(tmp_path, "Linux"),
        copilot_profiles=[profile],
        profile_assignment=policy,
    )
    record = tracking.WorktreeRecord(
        worktree_id="wt-cli",
        branch="worktree/wt-cli",
        worktree_path=str(tmp_path / "worktrees" / "wt-cli"),
        repo="example",
        machine="test",
        platform="linux",
        started_at="2026-12-01T00:00:00Z",
        last_resumed_at="2026-12-01T00:00:00Z",
        resume_count=1,
        title="",
        status="active",
        completed_at=None,
    )
    allocate_called = False

    def fail_allocate(*_a: Any, **_kw: Any) -> Any:
        nonlocal allocate_called
        allocate_called = True
        raise AssertionError("fresh --json --bridge launch must not allocate an automatic profile")

    monkeypatch.setattr(profile_assignment, "allocate_best_effort", fail_allocate)

    args = argparse.Namespace(
        json=True,
        bridge=True,
        profile=None,
        recovery=False,
        emergency=False,
        dry_run=False,
        copilot_args=[],
        native_resume_session=None,
        bridge_acquisition=None,
    )
    selection = resolve_launch_cli._launch_profile_selection(
        config, args, record, lane="new", generation_key="new:wt-cli",
    )
    assert selection.profile is None
    assert not allocate_called

    # Explicit profile selection still works even for --json --bridge.
    explicit = resolve_launch_cli._launch_profile_selection(
        config,
        args,
        record,
        lane="new",
        generation_key="new:wt-cli",
        explicit_profile=profile,
    )
    assert explicit.profile == profile
