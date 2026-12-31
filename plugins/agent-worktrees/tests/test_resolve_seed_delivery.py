"""resume-prompt-durable-seed-and-mux-fix: ``resolve --worktree-id --json``
delivers a seed as a durable ``--interactive`` argument on the returned
launch command itself -- never a mux pane send-keys side-channel -- so it
works identically whether the real launcher ends up wrapping this command in
a mux pane or running it directly (``--no-mux``). Exercises the REAL
``_resolve_json_mode`` worktree-id branch end to end (the one
``agent-worktrees resolve --worktree-id <id> --json`` -- what Worktree
Manager's Picker and ``launch-session.{ps1,sh}`` actually call -- hits),
stubbing only true I/O boundaries (git, mux, the launch-profile/env
plumbing), exactly mirroring ``test_codename_cli.py``'s own established
pattern for driving ``cmd_resolve`` against a real tracking record.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest
from agent_procutil import no_window_kwargs
from machine_transport import detect_platform, legacy_alias_forms

from agent_worktrees import config as cfg
from agent_worktrees import activity, git_ops, installer, launch_seed_state, local_cache_refresh
from agent_worktrees import push_timeout, resolve_cli, sessions, tracking
from agent_worktrees.sessions import LiveVerdict
from agent_worktrees.tracking_lifecycle import create_new_record

m = importlib.import_module("agent_worktrees.__main__")


def _stub_launch_plumbing(monkeypatch: pytest.MonkeyPatch, config: cfg.Config) -> None:
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", config.repo_name)
    for record in tracking.list_records(cfg.tracking_dir()):
        Path(record.worktree_path).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(m.cfg, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(m.cfg, "detect_platform", lambda: config.platform)
    # Seed-routing fixtures use synthetic checkout paths; native trust has its own suite.
    monkeypatch.setattr(m.permissions, "ensure_trusted_folder", lambda *a: False)
    monkeypatch.setattr(
        m, "_preflight_launch",
        lambda *_a, **_k: SimpleNamespace(error=None, config_root_path=None),
    )
    monkeypatch.setattr(
        m, "_launch_profile_selection",
        lambda *_a, **_k: SimpleNamespace(profile=None, assignment=None),
    )
    monkeypatch.setattr(m, "_reflect_assignment", lambda *_a, **_k: None)
    monkeypatch.setattr(m, "_build_launch_cmd", lambda *_a, **_k: ["copilot"])
    monkeypatch.setattr(m, "_repo_session_env", lambda *_a, **_k: {})
    monkeypatch.setattr(m, "_build_env", lambda *_a, **_k: {})
    monkeypatch.setattr(m, "_apply_assignment_env", lambda env, _selection: env)
    monkeypatch.setattr(m.activity, "log_event", lambda *_a, **_k: None)
    monkeypatch.setattr(m.sessions, "find_latest_session_id_fast", lambda *_a, **_k: None)
    monkeypatch.setattr(m.sessions, "verify_worktree_active", lambda *_a, **_k: LiveVerdict())


def _create_config(tmp_path: Path, **overrides: Any) -> cfg.Config:
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    base: dict[str, Any] = dict(
        srcroot=str(tmp_path),
        machine="test",
        platform=detect_platform(),
        repo_name="demo-repo",
        repos={
            "demo-repo": cfg.RepoConfig(
                anchor=str(anchor),
                worktree_root=str(tmp_path),
            )
        },
    )
    base.update(overrides)
    config = cfg.Config(**base)
    project_dir = cfg.project_dir(config.repo_name)
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "config.yaml").write_text(json.dumps({
        "repo_name": config.repo_name, "machine": config.machine, "platform": config.platform,
        "repos": {config.repo_name: {
            "anchor": str(anchor), "worktree_root": config.default_repo.worktree_root,
        }},
    }), encoding="utf-8")
    return config


def _args(**overrides: Any) -> argparse.Namespace:
    base = dict(
        json=True, base=False, new_worktree=False, auto=False, machine=None,
        environment=None, worktree_id="wt-a", codename=None, seed=None,
        bare_resume=False, restore=False, target_no_mux=False, no_mux=False,
        no_resume=False,
        defer_new_seed=True,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def _resume_plan(config: cfg.Config, record: tracking.WorktreeRecord, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], *, surface: str, command: list[str] | None=None, build_command: Callable[..., list[str]] | None=None, selection_calls: list[dict[str, Any]] | None=None, **kwargs: Any) -> tuple[int, dict[str, Any]]:
    from agent_worktrees import resolve_launch_cli as rlc

    args = _args(
        json=surface == "json", dry_run=False, no_fast_forward=True,
        profile=None, **kwargs,
    )
    command = command if command is not None else ["copilot"]
    def selection(*args: Any, **kwargs: Any) -> SimpleNamespace:
        if selection_calls is not None:
            selection_calls.append(kwargs)
        return SimpleNamespace(profile=None, assignment=None)
    builder = build_command or (lambda *a, **kw: command)
    monkeypatch.setattr(m, "_build_launch_cmd", builder)
    if surface == "json":
        if selection_calls is not None:
            monkeypatch.setattr(m, "_launch_profile_selection", selection)
        code = resolve_cli.cmd_resolve(args)
        payload = json.loads(capfd.readouterr().out)
        return code, payload.get("launch", payload)
    monkeypatch.setattr(rlc, "_dispatch_validate_profile_assignment_config", lambda *a: None)
    monkeypatch.setattr(sessions, "resolve_resume_target", lambda *a: None)
    monkeypatch.setattr(tracking, "stamp_mux_live", lambda *a, **kw: None)
    monkeypatch.setattr(tracking, "stamp_bound_live", lambda *a, **kw: None)
    monkeypatch.setattr(
        rlc, "_dispatch_launch_profile_selection",
        selection,
    )
    monkeypatch.setattr(rlc, "_dispatch_reflect_assignment", lambda *a: None)
    monkeypatch.setattr(rlc, "_dispatch_apply_assignment_env", lambda env, selection: env)
    monkeypatch.setattr(rlc, "_build_launch_cmd", builder)
    monkeypatch.setattr(rlc, "_build_env", lambda *a, **kw: {})
    monkeypatch.setattr(rlc, "_repo_session_env", lambda *a: {})
    monkeypatch.setattr(rlc, "_preflight_launch", lambda *a: SimpleNamespace(error=None))
    plans: list[dict[str, Any]] = []
    monkeypatch.setattr(rlc, "_emit_plan", plans.append)
    code = rlc._resolve_resume_context(rlc.ResolveLaunchContext(
        config=config, args=args, record=record,
    ))
    return code, plans[-1]


def _tool_preparation_result(monkeypatch: pytest.MonkeyPatch, *, blocked: bool) -> None:
    from agent_worktrees import copilot_plugin_profile, local_cache_refresh

    def prepare(*args: Any, **kwargs: Any) -> dict[str, str]:
        if blocked:
            raise RuntimeError("selected tool roster conflict")
        return {"action": "no-op"}
    monkeypatch.setattr(copilot_plugin_profile, "prepare_checkout", prepare)
    monkeypatch.setattr(local_cache_refresh, "prepare_for_launch", lambda *a, **kw:
                        local_cache_refresh.RefreshResult(
                            "failed", blocking=1, detail="selected tool roster conflict" if blocked else "optional copy failure",
                            tool_roster_blocked=blocked))


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("no_resume", [False, True])
def test_json_resume_selects_model_policy_before_building_the_native_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str], recovery: bool, no_resume: bool,
) -> None:
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    builder = m._build_launch_cmd
    _stub_launch_plumbing(monkeypatch, config)
    monkeypatch.setattr(m, "_build_launch_cmd", builder)
    monkeypatch.setattr(sessions, "find_latest_session_id_fast", lambda *a: "history-s1")
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(json.dumps({
        "model": "gpt-6.1-sol", "effortLevel": "medium", "fusionTier": "high", "contextTier": "long_context",
    }), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert resolve_cli.cmd_resolve(_args(
        no_mux=True, recovery=recovery, no_resume=no_resume,
    )) == 0
    command = json.loads(capfd.readouterr().out)["launch"]["cmd"]
    native = json.loads(command[command.index("-NativeArgumentsJson") + 1])["args"] \
        if "-NativeArgumentsJson" in command else command
    assert ("--model" in native) is no_resume
    assert ("--reasoning-effort" in native) is no_resume
    assert "--fusion-tier" not in native
    assert ("--resume=history-s1" in native) is not no_resume
    assert native[native.index("--context") + 1] == "long_context"


@pytest.mark.parametrize("surface", ["json", "interactive"])
@pytest.mark.parametrize("recovery", [False, True])
def test_native_resume_preserves_saved_preferences_in_the_generated_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str], surface: str, recovery: bool,
) -> None:
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path, auto_fast_forward=False)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, codename="already-set",
    )
    builder = m._build_launch_cmd
    _stub_launch_plumbing(monkeypatch, config)
    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "settings.json").write_text(json.dumps({
        "model": "auto", "effortLevel": "medium", "fusionTier": "high", "contextTier": "long_context",
    }), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    code, plan = _resume_plan(
        config, record, monkeypatch, capfd, surface=surface, build_command=builder,
        no_resume=True, native_resume_session="native-original", no_mux=True,
        recovery=recovery,
    )

    assert code == 0
    command = plan["cmd"]
    assert command[command.index("--native-resume-session") + 1] == "native-original"
    native = json.loads(command[command.index("-NativeArgumentsJson") + 1])["args"] \
        if "-NativeArgumentsJson" in command else command
    assert "--model" not in native
    assert "--reasoning-effort" not in native
    assert "--fusion-tier" not in native
    assert native[native.index("--context") + 1] == "long_context"


@pytest.mark.parametrize("surface", ["json", "interactive"])
@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize("blocked", [False, True])
def test_base_resolvers_block_tool_roster_but_not_optional_copy_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], surface: str, defer: bool, blocked: bool,
) -> None:
    from agent_worktrees import resolve_launch_cli as rlc

    config = _create_config(tmp_path)
    config = replace(config, repos={config.repo_name:
                                   replace(config.default_repo, copilot_plugin_profile="tools.json")})
    _stub_launch_plumbing(monkeypatch, config)
    _tool_preparation_result(monkeypatch, blocked=blocked)
    args = _args(base=True, worktree_id=None, dry_run=False, no_mux=True, profile=None,
                 defer_projections=defer)
    if surface == "json":
        code = resolve_cli.cmd_resolve(args)
        plan = json.loads(capfd.readouterr().out)
    else:
        monkeypatch.setattr(git_ops, "get_dirty_files", lambda *a: [])
        plans: list[dict[str, Any]] = []
        monkeypatch.setattr(rlc, "_emit_plan", plans.append)
        code = rlc._resolve_base_repo(config, args)
        plan = plans[-1]
    assert code == (3 if blocked else 0)
    if blocked:
        assert plan.get("action") != "exec"
        assert "tool roster conflict" in plan["error"]
        assert "cmd" not in plan
    else:
        assert plan["action"] == "exec"


@pytest.mark.parametrize("tty", [True, False])
@pytest.mark.parametrize("dry_run", [False, True])
def test_interactive_base_resolve_emits_anchor_plan_not_picker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tty: bool, dry_run: bool,
) -> None:
    """launch-session.sh's anchor leg calls ``resolve --base`` without --json
    while capturing stdout; it must get the anchor plan, never the Picker."""
    from agent_worktrees import resolve_launch_cli as rlc

    config = _create_config(tmp_path)
    _stub_launch_plumbing(monkeypatch, config)
    _tool_preparation_result(monkeypatch, blocked=False)
    monkeypatch.setattr(git_ops, "get_dirty_files", lambda *a: [])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: tty, raising=False)
    plans: list[dict[str, Any]] = []
    monkeypatch.setattr(m, "_emit_plan", plans.append)
    monkeypatch.setattr(rlc, "_emit_plan", plans.append)

    def picker(*_a: Any, **_k: Any) -> int:
        raise AssertionError("interactive --base must not open the Picker")

    monkeypatch.setattr(m, "_run_new_picker", picker)
    monkeypatch.setattr(m, "run_legacy_picker", picker, raising=False)
    monkeypatch.setattr(resolve_cli, "run_legacy_picker", picker)
    args = _args(json=False, base=True, worktree_id=None, dry_run=dry_run,
                 profile=None, defer_projections=False)

    assert resolve_cli.cmd_resolve(args) == 0
    if dry_run:
        assert plans[-1] == {"action": "none", "exit_code": 0}
    else:
        assert plans[-1]["action"] == "exec"
        assert plans[-1]["work_dir"] == config.default_repo.anchor
        assert plans[-1]["worktree_id"] is None
        assert plans[-1]["no_mux"] is True


@pytest.mark.parametrize("surface", ["json", "interactive"])
@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize("blocked", [False, True])
def test_resume_resolvers_block_tool_roster_but_not_optional_copy_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], surface: str, defer: bool, blocked: bool,
) -> None:
    from agent_worktrees import worktree_trust

    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path, auto_fast_forward=False)
    config = replace(config, repos={config.repo_name:
                                   replace(config.default_repo, copilot_plugin_profile="tools.json")})
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), config.repo_name, "test",
        config.platform, directory, codename="already-set")
    _stub_launch_plumbing(monkeypatch, config)
    monkeypatch.setattr(worktree_trust, "ensure_record_trusted", lambda *a: None)
    _tool_preparation_result(monkeypatch, blocked=blocked)
    code, plan = _resume_plan(config, record, monkeypatch, capfd, surface=surface,
                              no_resume=True, no_mux=True, defer_projections=defer)
    assert code == (3 if blocked else 0)
    if blocked:
        assert plan.get("action") != "exec"
        assert "tool roster conflict" in plan["error"]
        assert "cmd" not in plan
    else:
        assert plan["action"] == "exec"


@pytest.mark.parametrize("surface", ["json", "interactive"])
def test_native_resume_is_carried_to_the_real_deferred_owner_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], surface: str,
) -> None:
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path, auto_fast_forward=False)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, codename="already-set",
    )
    _stub_launch_plumbing(monkeypatch, config)
    selected: list[dict[str, Any]] = []
    code, plan = _resume_plan(
        config, record, monkeypatch, capfd, surface=surface,
        no_resume=True, native_resume_session="native-original", selection_calls=selected,
    )
    assert code == 0
    command = plan["cmd"]
    assert command[command.index("--native-resume-session") + 1] == "native-original"
    assert "--admission-only" in command
    assert command[-2:] == ["--", "copilot"]
    assert len(selected) == 1
    assert selected[0]["resume_session"] == "native-original"
    assert selected[0]["allocate_new"] is False


@pytest.mark.parametrize("surface", ["json", "interactive"])
@pytest.mark.parametrize("intent", ["plain", "typed", "seed_id"])
def test_live_open_held_backend_admission_preserves_intent_and_refuses_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], surface: str, intent: str,
) -> None:
    from agent_worktrees import launch_admission

    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path, auto_fast_forward=False)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, codename="already-set",
    )
    _stub_launch_plumbing(monkeypatch, config)
    saved = launch_seed_state.stage(record.yaml_path, kind="new", text="retain the original")
    assert saved is not None
    before = launch_seed_state.state_path(record.yaml_path).read_bytes()
    monkeypatch.setattr(m.sessions, "verify_worktree_active", lambda *a: LiveVerdict(active=True))
    changes: dict[str, Any] = (
        {"seed": "do not replace"} if intent == "typed"
        else {"seed_id": saved.seed_id} if intent == "seed_id" else {}
    )
    with launch_admission.guard(record.yaml_path):
        code, plan = _resume_plan(
            config, record, monkeypatch, capfd, surface=surface, **changes,
        )
    if intent == "plain":
        assert code == 0 and not plan["seed_pending"]
        assert "--admission-only" in plan["cmd"] and plan["cmd"][-2:] == ["--", "copilot"]
    else:
        assert code == 3 and "launch admission is busy" in plan["error"]
    assert launch_seed_state.state_path(record.yaml_path).read_bytes() == before
    assert launch_seed_state.peek(record.yaml_path) == saved


@pytest.mark.parametrize("surface", ["json", "interactive"])
def test_preplanned_bare_launch_is_fenced_and_preserves_retained_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], surface: str,
) -> None:
    from agent_worktrees import launch_admission

    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path, auto_fast_forward=False)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, codename="already-set",
    )
    _stub_launch_plumbing(monkeypatch, config)
    before_seed = launch_seed_state.stage(record.yaml_path, kind="new", text="retained private intent")
    assert before_seed is not None
    before = launch_seed_state.state_path(record.yaml_path).read_bytes()
    consumer = [sys.executable, "-c", "print('bare-backend-started')"]
    code, plan = _resume_plan(
        config, record, monkeypatch, capfd, surface=surface, command=consumer, bare_resume=True,
    )
    assert code == 0 and "--admission-only" in plan["cmd"]
    assert "--preserve-seed-id" in plan["cmd"] and before_seed.seed_id in plan["cmd"]
    assert not plan["seed_pending"] and "--interactive" not in plan["cmd"]
    environment = {
        **os.environ,
        "PYTHONPATH": str(Path(resolve_cli.__file__).resolve().parents[1]),
    }
    with launch_admission.guard(record.yaml_path):
        blocked = push_timeout.run_bounded(plan["cmd"], cwd=None, timeout=15, env=environment)
    assert blocked.returncode == 3 and "launch admission is busy" in blocked.stderr
    assert "bare-backend-started" not in blocked.stdout
    admitted = push_timeout.run_bounded(plan["cmd"], cwd=None, timeout=15, env=environment)
    assert admitted.returncode == 0, admitted.stderr
    assert admitted.stdout.strip() == "bare-backend-started"
    assert launch_seed_state.state_path(record.yaml_path).read_bytes() == before
    assert launch_seed_state.peek(record.yaml_path) == before_seed


@pytest.mark.parametrize("surface", ["json", "interactive"])
def test_live_plan_cannot_start_backend_after_original_exits_during_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], surface: str,
) -> None:
    from agent_worktrees import launch_admission, launch_seed_exec

    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path, auto_fast_forward=False)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, codename="already-set",
    )
    _stub_launch_plumbing(monkeypatch, config)
    environment = {
        **os.environ,
        "PYTHONPATH": str(Path(resolve_cli.__file__).resolve().parents[1]),
    }
    original = subprocess.Popen(
        launch_seed_exec.deferred_command(
            [sys.executable, "-c", "print('backend-ready',flush=True); input()"],
            record.yaml_path, admission_only=True,
        ),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=environment, **no_window_kwargs(),
    )
    assert original.stdin is not None and original.stdout is not None and original.stderr is not None
    try:
        assert original.stdout.readline().strip() == "backend-ready"
        monkeypatch.setattr(m.sessions, "verify_worktree_active", lambda *a: LiveVerdict(active=True))
        consumer = [sys.executable, "-c", "print('replacement-started')"]
        code, plan = _resume_plan(
            config, record, monkeypatch, capfd, surface=surface, command=consumer,
        )
        assert code == 0 and "--admission-only" in plan["cmd"]
        original.stdin.write("\n")
        original.stdin.flush()
        assert original.wait(timeout=10) == 0
        monkeypatch.setattr(m.sessions, "verify_worktree_active", lambda *a: LiveVerdict())
        with launch_admission.guard(record.yaml_path):
            blocked = push_timeout.run_bounded(
                plan["cmd"], cwd=None, timeout=15, env=environment,
            )
        assert blocked.returncode == 3 and "launch admission is busy" in blocked.stderr
        assert "replacement-started" not in blocked.stdout
        admitted = push_timeout.run_bounded(
            plan["cmd"], cwd=None, timeout=15, env=environment,
        )
        assert admitted.returncode == 0, admitted.stderr
        assert admitted.stdout.strip() == "replacement-started"
    finally:
        if original.poll() is None:
            original.kill()
            original.wait(timeout=10)
        for stream in (original.stdin, original.stdout, original.stderr):
            assert stream is not None
            stream.close()


@pytest.mark.parametrize("no_mux", [False, True])
def test_explicit_resume_seed_is_staged_with_history_and_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], no_mux: bool,
) -> None:
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    monkeypatch.setattr(m.sessions, "find_latest_session_id_fast", lambda *_a, **_k: "history-s1")

    rc = resolve_cli.cmd_resolve(_args(seed="do the thing", no_mux=no_mux))

    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    cmd = payload["launch"]["cmd"]
    assert payload["launch"]["seed_pending"] is True
    assert payload["launch"]["seed_kind"] == "resume"
    assert payload["launch"]["record_path"] == str(directory / "wt-a.yaml")
    assert type(payload["launch"]["pane_shell_version"]) is int
    assert payload["launch"]["pane_shell_version"] == 1
    observed_seed = launch_seed_state.peek(directory / "wt-a.yaml")
    assert observed_seed is not None
    assert observed_seed.text == "do the thing"
    assert "--resume=history-s1" in cmd
    assert tracking.load_record(directory / "wt-a.yaml").pending_seed is None
    # The real, full flag name -- never the short -i, which PowerShell's own
    # argument parser can intercept before it reaches copilot on Windows.
    assert "-i" not in cmd


def test_pending_seed_is_retained_until_the_returned_command_executes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    """Planning alone cannot consume New ownership before final rejection."""
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, pending_seed="queued at creation",
    )
    _stub_launch_plumbing(monkeypatch, config)

    rc = resolve_cli.cmd_resolve(_args(seed=None))

    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    cmd = payload["launch"]["cmd"]
    assert cmd[1:3] == ["-m", "agent_worktrees.launch_seed_exec"]
    assert "--interactive" not in cmd
    reloaded = tracking.load_record(directory / "wt-a.yaml")
    assert reloaded.pending_seed is None
    observed_seed = launch_seed_state.peek(directory / "wt-a.yaml")
    assert observed_seed is not None
    assert observed_seed.text == "queued at creation"


@pytest.mark.parametrize("bare_resume", [False, True])
@pytest.mark.parametrize("live", [False, True])
def test_no_seed_cold_launch_has_execution_admission_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], bare_resume: bool, live: bool,
) -> None:
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    monkeypatch.setattr(m.sessions, "verify_worktree_active", lambda *a: LiveVerdict(active=live))

    rc = resolve_cli.cmd_resolve(_args(seed=None, bare_resume=bare_resume))

    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    assert "--interactive" not in payload["launch"]["cmd"]
    assert "--admission-only" in payload["launch"]["cmd"]
    assert payload["launch"]["cmd"][-2:] == ["--", "copilot"]
    assert not payload["launch"]["seed_pending"]


@pytest.mark.parametrize(("machine", "environment"), [
    ("Example-Host", "WSL"),
    ("example-host-wsl", None),
])
def test_resume_preserves_historical_host_and_separate_wsl_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], machine: str, environment: str | None,
) -> None:
    directory = tmp_path / "state" / "worktrees"
    directory.mkdir(parents=True)
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    monkeypatch.setattr(cfg, "project_dir", lambda _project=None: directory.parent)
    monkeypatch.setattr(cfg, "detect_platform", lambda: "wsl")
    monkeypatch.setattr(socket, "gethostname", lambda: "example-host")
    config = _create_config(tmp_path, machine="example-host-wsl", platform="wsl")
    (directory.parent / "config.yaml").write_text(json.dumps({
        "repo_name": config.repo_name, "machine": config.machine, "platform": "wsl",
        "repos": {config.repo_name: {
            "anchor": config.default_repo.anchor,
            "worktree_root": config.default_repo.worktree_root,
        }},
    }), encoding="utf-8")
    work_dir = Path(config.default_repo.worktree_root) / "wt-a"
    work_dir.mkdir(parents=True)
    (Path(config.default_repo.anchor) / "machines.yaml").write_text(
        "machines:\n"
        "  example-host:\n"
        "    ssh:\n"
        "      environments:\n"
        "        - {name: windows, alias: native-ssh}\n"
        "        - {name: wsl, alias: guest-ssh}\n",
        encoding="utf-8",
    )
    create_new_record(
        "wt-a", "worktree/wt-a", str(work_dir), "demo-repo", "example-host",
        "wsl", directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    monkeypatch.setattr(
        resolve_cli, "_emit_remote_plan_for_env",
        lambda *_args, **_kwargs: pytest.fail("The local WSL record must not dispatch through SSH"),
    )

    assert resolve_cli.cmd_resolve(_args(machine=machine, environment=environment)) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["launch"]["action"] == "exec"
    assert payload["launch"]["work_dir"] == str(work_dir)
    record = tracking.load_record(directory / "wt-a.yaml")
    assert (record.machine, record.platform, record.resume_count) == ("example-host", "wsl", 1)


ALIAS_RESUME_CELLS = [
    (platform, alias)
    for platform in ("windows", "wsl")
    for base in ("Example-Host", "Generated-Host", "Legacy-Alias", "Example Workstation")
    for form in legacy_alias_forms(base, platform)
    for alias in (form, form.swapcase())
]


@pytest.mark.parametrize("platform,alias", ALIAS_RESUME_CELLS)
def test_actual_local_resume_alias_grid_preserves_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], platform: str, alias: str) -> None:
    directory = tmp_path / "state" / "worktrees"
    directory.mkdir(parents=True)
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    monkeypatch.setattr(cfg, "project_dir", lambda _project=None: directory.parent)
    monkeypatch.setattr(cfg, "detect_platform", lambda: platform)
    monkeypatch.setattr(socket, "gethostname", lambda: "Generated-Host")
    current = "Example-Host-wsl" if platform == "wsl" else "Example-Host"
    config = _create_config(tmp_path, machine=current, platform=platform)
    (directory.parent / "config.yaml").write_text(json.dumps({
        "repo_name": config.repo_name, "machine": current, "platform": platform,
        "repos": {config.repo_name: {
            "anchor": config.default_repo.anchor, "worktree_root": config.default_repo.worktree_root,
        }},
    }), encoding="utf-8")
    (Path(config.default_repo.anchor) / "machines.yaml").write_text(json.dumps({"machines": {
        "Example-Host": {
            "hostname": "Generated-Host", "alias": "Legacy-Alias",
            "display_name": "Example Workstation", "ssh": {"environments": [
                {"name": "windows", "alias": "native-profile"},
                {"name": "wsl", "alias": "guest-profile"},
            ]},
        },
    }}), encoding="utf-8")
    checkout = Path(config.default_repo.worktree_root) / "wt-a"
    checkout.mkdir(parents=True)
    create_new_record(
        "wt-a", "worktree/wt-a", str(checkout), config.repo_name, alias, platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    monkeypatch.setattr(
        resolve_cli, "_emit_remote_plan_for_env",
        lambda *_args, **_kwargs: pytest.fail("same execution tuple must not self-SSH"),
    )
    assert resolve_cli.cmd_resolve(_args(machine=alias, environment=platform)) == 0
    assert json.loads(capfd.readouterr().out)["launch"]["work_dir"] == str(checkout)
    record = tracking.load_record(directory / "wt-a.yaml")
    assert (record.machine, record.platform, record.resume_count) == ("Example-Host", platform, 1)


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell consumer unavailable")
def test_cold_resume_plan_obeys_native_evidence_at_powershell_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import venv

    from agent_procutil.owned_process import run_caller_owned
    from agent_worktrees import output

    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    platform = detect_platform()
    config = _create_config(tmp_path, platform=platform)
    work_dir = tmp_path / "wt-a"
    work_dir.mkdir()
    create_new_record(
        "wt-a", "worktree/wt-a", str(work_dir), "demo-repo", "test",
        platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    consumer = tmp_path / "capture.ps1"
    marker = tmp_path / "consumer-started"
    consumer.write_text(
        "[IO.File]::WriteAllText('" + str(marker).replace("'", "''") + "', 'started')\n"
        "ConvertTo-Json -InputObject @($args) -Compress\n", encoding="utf-8",
    )
    monkeypatch.setattr(
        m, "_build_launch_cmd",
        lambda *_a, **_k: [
            shutil.which("pwsh"), "-NoProfile", "-NoLogo", "-File",
            str(Path(__file__).resolve().parents[1] / "scripts/default-setup.ps1"),
            # Seed execution gets its explicit interpreter from the plan.
            # This fixture has no installed runtime for optional activity logging.
            "-CopilotPath", str(consumer),
        ],
    )
    monkeypatch.setattr(m.sessions, "find_latest_session_id_fast", lambda *_a, **_k: "history-s1")
    seed = "quotes ' and \" ; $value\nsecond line"
    with output.capture_json_output() as captured:
        assert resolve_cli.cmd_resolve(_args(seed=seed, no_mux=True)) == 0
    plan = json.loads(captured.getvalue())["launch"]
    assert plan["cmd"][:3] == [sys.executable, "-m", "agent_worktrees.launch_seed_exec"]
    # Both the outer owner and setup's isolated Python child need this
    # fixture's cold-probe I/O boundary, not an installed host mux/runtime.
    runtime = tmp_path / "seed-runtime"
    venv.EnvBuilder(with_pip=False).create(runtime)
    if os.name == "nt":
        python, site = runtime / "Scripts/python.exe", runtime / "Lib/site-packages"
    else:
        python = runtime / "bin/python"
        site = runtime / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    (site / "fixture.pth").write_text(
        "\n".join(str(Path(path).resolve()) for path in sys.path if path) + "\n", encoding="utf-8")
    # Windows is the unknown-evidence control, independent of host PSMux.
    probe_kwargs = "probes_ok=False, mux_probe_ok=False" if os.name == "nt" else ""
    (site / "sitecustomize.py").write_text(
        "from agent_worktrees import sessions\n"
        f"sessions.verify_worktree_active = lambda *a: sessions.LiveVerdict({probe_kwargs})\n",
        encoding="utf-8")
    try:
        proc = run_caller_owned(
            [str(python), *plan["cmd"][1:]],
            timeout=20, max_stdout_bytes=1024 * 1024,
            max_stderr_bytes=1024 * 1024,
            cwd=work_dir,
            env={**os.environ, "AGENT_WORKTREES_MACHINE_SETTINGS_RECONCILED": "1"},
        )
    except subprocess.TimeoutExpired as error:
        pytest.fail(f"Native seed handoff timed out: stdout={error.stdout!r}; stderr={error.stderr!r}")
    if os.name == "nt":
        assert proc.returncode == 3, proc.stderr
        assert "Could not verify cold Copilot handoff" in proc.stderr
        staged = launch_seed_state.peek(directory / "wt-a.yaml")
        assert staged is not None
        assert staged.text == seed and staged.handoff_id is None
        assert not marker.exists()
        return
    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8") == "started"
    assert json.loads(proc.stdout.splitlines()[-1]) == ["--resume=history-s1", "--interactive", seed]
    assert tracking.load_record(directory / "wt-a.yaml").pending_seed is None
    assert launch_seed_state.peek(directory / "wt-a.yaml") is None


def test_no_mux_launch_still_gets_the_seed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    """resume-prompt-durable-seed-and-mux-fix's whole point: the seed is
    carried durably in the launch args, so a --no-mux resume gets it exactly
    the same way a muxed one does -- there is no pane either way for the old
    send-keys mechanism to even target."""
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)

    rc = resolve_cli.cmd_resolve(_args(seed="do the thing", no_mux=True))

    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["launch"]["seed_pending"] is True
    observed_seed = launch_seed_state.peek(directory / "wt-a.yaml")
    assert observed_seed is not None
    assert observed_seed.text == "do the thing"


@pytest.mark.skipif(os.name != "posix", reason="Native POSIX JSON setup plan")
def test_default_json_resume_selects_native_setup_without_a_mux_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    from agent_worktrees import launch_seed_contract, launch_seed_exec, manager_launch_cli

    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    monkeypatch.delenv("BASH_ENV", raising=False)
    config = _create_config(tmp_path)
    create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    runtime = tmp_path / "runtime"
    scripts = runtime / "scripts"
    shutil.copytree(Path(__file__).resolve().parents[1] / "scripts", scripts)
    monkeypatch.setattr(installer, "install_dir", lambda: runtime)
    monkeypatch.setattr(manager_launch_cli, "_worktree_manager_root", lambda: tmp_path / "manager")
    monkeypatch.setattr(launch_seed_contract, "supports_posix_setup", lambda _root: True)
    monkeypatch.setattr(
        m, "_build_launch_cmd",
        lambda *_a, **_k: ["/bin/bash", str(scripts / "default-setup.sh"), "--stdio"],
    )

    assert resolve_cli.cmd_resolve(_args(seed="direct JSON seed")) == 0

    plan = json.loads(capfd.readouterr().out)["launch"]
    assert plan["no_mux"] and plan["seed_pending"]
    index = launch_seed_exec.native_setup_index(plan["cmd"])
    assert index is not None
    assert Path(plan["cmd"][index]).is_relative_to(directory / "launch-attempts")
    observed_seed = launch_seed_state.peek(directory / "wt-a.yaml")
    assert observed_seed is not None
    assert observed_seed.text == "direct JSON seed"


def test_bare_resume_leaves_a_persisted_pending_seed_queued_in_json_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    """A persisted `pending_seed` must stay queued (never claimed/injected)
    for a `--bare-resume --json` resume, the same as the non-JSON
    `_resolve_resume_context` path already guarantees -- bare resume
    launches Copilot in HOME with no resumed conversation for a seed to
    join. Without this guard the JSON path's own claim-and-embed block ran
    unconditionally and silently consumed the queued seed even though
    `--bare-resume` never delivers it."""
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, pending_seed="queued at creation",
    )
    _stub_launch_plumbing(monkeypatch, config)

    rc = resolve_cli.cmd_resolve(_args(seed=None, bare_resume=True))

    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    assert "--interactive" not in payload["launch"]["cmd"]
    reloaded = tracking.load_record(directory / "wt-a.yaml")
    assert reloaded.pending_seed is None
    observed_seed = launch_seed_state.peek(directory / "wt-a.yaml")
    assert observed_seed is not None
    assert observed_seed.text == "queued at creation"


@pytest.mark.parametrize("verdict", [
    LiveVerdict(active=True, mux_live=True, live_session_ids=["s1"]),
    LiveVerdict(active=False, mux_live=True),
    LiveVerdict(active=True, live_session_ids=["bare-s1"], bare=True),
    LiveVerdict(probes_ok=False, mux_probe_ok=False),
    LiveVerdict(probes_ok=False, mux_probe_ok=True),
    None,
])
def test_live_or_uncertain_json_resume_rejects_and_keeps_seed_for_next_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], verdict: LiveVerdict,
) -> None:
    """Failed Resume attempts retain their typed intent, never inject live."""
    from agent_worktrees import sessions as sessions_mod

    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    monkeypatch.setattr(
        sessions_mod, "verify_worktree_active",
        lambda *_a, **_k: verdict,
    )

    rc = resolve_cli.cmd_resolve(_args(seed="do the thing"))

    assert rc == 3
    payload = json.loads(capfd.readouterr().out)
    assert "launch" not in payload
    assert "seed remains staged" in payload["error"]
    reloaded = tracking.load_record(directory / "wt-a.yaml")
    assert reloaded.pending_seed is None
    assert reloaded.resume_count == 0
    saved = launch_seed_state.peek(directory / "wt-a.yaml")
    assert saved is not None
    assert saved.kind == "resume" and saved.text == "do the thing"
    monkeypatch.setattr(sessions_mod, "verify_worktree_active", lambda *_a, **_k: LiveVerdict())
    assert resolve_cli.cmd_resolve(_args()) == 0
    retry = json.loads(capfd.readouterr().out)["launch"]
    assert retry["seed_pending"] is True and retry["seed_id"] == saved.seed_id


def test_explicit_newer_resume_intent_supersedes_old_creation_without_live_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    """An explicit replacement changes the saved intent, not the live session."""
    from agent_worktrees import pending_seed as pending_seed_mod
    from agent_worktrees import sessions as sessions_mod

    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, pending_seed="new-worktree prompt",
    )
    _stub_launch_plumbing(monkeypatch, config)
    monkeypatch.setattr(
        sessions_mod, "verify_worktree_active",
        lambda *_a, **_k: LiveVerdict(active=True, mux_live=True),
    )
    def unexpected_queue(*_a: Any, **_k: Any) -> None:
        raise AssertionError("Resume must use typed daemon state, not legacy New queue")
    monkeypatch.setattr(pending_seed_mod, "set_pending_seed", unexpected_queue)

    rc = resolve_cli.cmd_resolve(_args(seed="do the thing"))

    assert rc == 3
    payload = json.loads(capfd.readouterr().out)
    assert "launch" not in payload
    assert tracking.load_record(directory / "wt-a.yaml").pending_seed is None
    saved = launch_seed_state.peek(directory / "wt-a.yaml")
    assert saved is not None
    assert saved.kind == "resume" and saved.text == "do the thing"


def test_degraded_mux_probe_is_treated_as_uncertain_not_confirmed_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    """A failed probe is not confirmation that the worktree is stopped."""
    from agent_worktrees import sessions as sessions_mod

    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    monkeypatch.setattr(
        sessions_mod, "verify_worktree_active",
        lambda *_a, **_k: LiveVerdict(probes_ok=False, mux_probe_ok=False),
    )

    rc = resolve_cli.cmd_resolve(_args(seed="do the thing"))

    assert rc == 3
    payload = json.loads(capfd.readouterr().out)
    assert "launch" not in payload
    reloaded = tracking.load_record(directory / "wt-a.yaml")
    assert reloaded.pending_seed is None


def test_reclaim_probe_failure_blocks_explicit_no_mux_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    """No mux does not prove no live Copilot; bound-process certainty matters."""
    from agent_worktrees import sessions as sessions_mod

    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    monkeypatch.setattr(
        sessions_mod, "verify_worktree_active",
        lambda *_a, **_k: LiveVerdict(
            mux_live=False, mux_probe_ok=True, probes_ok=False,
        ),
    )

    rc = resolve_cli.cmd_resolve(_args(seed="do the thing", no_mux=True))

    assert rc == 3
    payload = json.loads(capfd.readouterr().out)
    assert "launch" not in payload
    assert tracking.load_record(directory / "wt-a.yaml").pending_seed is None


def test_planning_never_claims_staged_seed_or_guesses_configured_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    """Explicit provenance: a delegated caller must not
    guess whether `cmd`'s own trailing argv is a claimed seed -- the
    returned plan's `seed_claimed` field is the sole source of truth, true
    only when `with_seed` actually ran in THIS call."""
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)

    rc = resolve_cli.cmd_resolve(_args(seed="do the thing"))

    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["launch"]["seed_claimed"] is False
    assert payload["launch"]["seed_pending"] is True

    create_new_record(
        "wt-b", "worktree/wt-b", str(tmp_path / "wt-b"), "demo-repo", "test",
        config.platform, directory,
    )
    (tmp_path / "wt-b").mkdir()
    rc = resolve_cli.cmd_resolve(_args(worktree_id="wt-b", seed=None))

    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["launch"]["seed_claimed"] is False


@pytest.mark.parametrize("no_mux", [False, True])
@pytest.mark.parametrize("verdict", [
    LiveVerdict(),
    LiveVerdict(active=True, mux_live=True, live_session_ids=["s1"]),
    LiveVerdict(active=False, mux_live=True),
    LiveVerdict(active=True, live_session_ids=["bare-s1"], bare=True),
    LiveVerdict(probes_ok=False),
    None,
])
def test_non_json_resume_seed_is_cold_start_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], verdict: LiveVerdict, no_mux: bool,
) -> None:
    """Both resolve surfaces enforce cold-only delivery and retry staging."""
    from agent_worktrees import resolve_launch_cli as rlc

    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path, auto_fast_forward=False)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, codename="already-set",
    )
    _stub_launch_plumbing(monkeypatch, config)
    monkeypatch.setattr(
        rlc, "_dispatch_validate_profile_assignment_config", lambda *_a, **_k: None)
    monkeypatch.setattr(
        sessions, "verify_worktree_active",
        lambda *_a, **_k: verdict,
    )
    monkeypatch.setattr(sessions, "resolve_resume_target", lambda *_a, **_k: "history-s1")
    monkeypatch.setattr(tracking, "stamp_mux_live", lambda *_a, **_k: None)
    monkeypatch.setattr(tracking, "stamp_bound_live", lambda *_a, **_k: None)
    monkeypatch.setattr(local_cache_refresh, "refresh_local_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(
        rlc, "_dispatch_launch_profile_selection",
        lambda *_a, **_k: SimpleNamespace(profile=None, assignment=None),
    )
    monkeypatch.setattr(rlc, "_dispatch_reflect_assignment", lambda *_a, **_k: None)
    monkeypatch.setattr(rlc, "_dispatch_apply_assignment_env", lambda env, _sel: env)
    monkeypatch.setattr(rlc, "_build_launch_cmd", lambda *_a, **_k: ["copilot"])
    monkeypatch.setattr(rlc, "_build_env", lambda *_a, **_k: {})
    monkeypatch.setattr(rlc, "_repo_session_env", lambda *_a, **_k: {})
    monkeypatch.setattr(rlc, "_preflight_launch", lambda *_a, **_k: SimpleNamespace(error=None))
    monkeypatch.setattr(activity, "log_event", lambda *_a, **_k: None)
    plans: list[dict[str, Any]] = []
    monkeypatch.setattr(rlc, "_emit_plan", plans.append)

    args = argparse.Namespace(
        json=False, base=False, dry_run=False, no_resume=False, no_mux=no_mux,
        bare_resume=False, seed="do the thing", no_fast_forward=False,
        profile=None,
    )
    context = rlc.ResolveLaunchContext(config=config, args=args, record=record)

    rc = rlc._resolve_resume_context(context)

    cold = verdict is not None and verdict.probes_ok and not verdict.active and not verdict.mux_live
    assert rc == (0 if cold else 3)
    if cold:
        assert "--resume=history-s1" in plans[-1]["cmd"]
        assert plans[-1]["seed_pending"] is True
        assert plans[-1]["seed_claimed"] is False
        assert plans[-1]["no_mux"] is no_mux
    else:
        assert plans[-1]["action"] == "error"
    reloaded = tracking.load_record(directory / "wt-a.yaml")
    assert reloaded.pending_seed is None
    observed_seed = launch_seed_state.peek(directory / "wt-a.yaml")
    assert observed_seed is not None
    assert observed_seed.text == "do the thing"


@pytest.mark.parametrize("verdict", [
    LiveVerdict(active=True, mux_live=True, probes_ok=False),
    LiveVerdict(active=True, bare=True, live_session_ids=["live"], mux_probe_ok=False, probes_ok=False),
    LiveVerdict(active=False, mux_live=True),
    LiveVerdict(active=False, mux_live=True, probes_ok=False),
])
def test_positive_live_open_keeps_staged_prompt_despite_secondary_probe_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], verdict: LiveVerdict,
) -> None:
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    saved = launch_seed_state.stage(record.yaml_path, kind="resume", text="retry later")
    assert saved is not None
    monkeypatch.setattr(m.sessions, "verify_worktree_active", lambda *a: verdict)
    assert resolve_cli.cmd_resolve(_args()) == 0
    plan = json.loads(capfd.readouterr().out)["launch"]
    assert not plan["seed_pending"] and "--admission-only" in plan["cmd"]
    assert plan["cmd"][-2:] == ["--", "copilot"]
    assert launch_seed_state.peek(record.yaml_path) == saved


@pytest.mark.parametrize("surface", ["json", "interactive"])
@pytest.mark.parametrize("kind", ["new", "resume"])
def test_plain_open_preserves_unconfirmed_handoff_without_resubmitting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], surface: str, kind: Literal["new", "resume"],
) -> None:
    from agent_worktrees import launch_seed_exec

    monkeypatch.setenv("AGENT_WORKTREES_RETAINED_SEED_PLANS", "1")
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    seed = launch_seed_state.stage(record.yaml_path, kind=kind, text="must not replay")
    assert seed is not None
    receipt = launch_seed_state.take(record.yaml_path, seed_id=seed.seed_id)
    retained = launch_seed_state.peek(record.yaml_path)
    assert retained is not None
    code, plan = _resume_plan(
        config, record, monkeypatch, capfd, surface=surface,
        command=["copilot", "--resume=saved-session"],
    )
    assert code == 0 and not plan["seed_pending"]
    assert plan["seed_preserved_id"] == seed.seed_id
    assert "--admission-only" in plan["cmd"]
    assert plan["cmd"][plan["cmd"].index("--preserve-seed-id") + 1] == seed.seed_id
    assert seed.text not in plan["cmd"] and "--interactive" not in plan["cmd"]
    for name in ("take", "finish", "restore"):
        monkeypatch.setattr(
            launch_seed_state, name,
            lambda *a, **k: pytest.fail("plain Open must not settle or replay a retained prompt"),
        )
    prepared = launch_seed_exec._prepare(
        record.yaml_path, ["copilot", "--resume=saved-session"],
        invoke=False, seed_id=None, admission_only=True, preserve_seed_id=seed.seed_id,
    )
    assert isinstance(prepared, launch_seed_exec.PreparedLaunch)
    assert prepared.argv == ["copilot", "--resume=saved-session"] and prepared.receipt is None
    assert launch_seed_state.peek(record.yaml_path) == retained
    assert retained.handoff_id == receipt["seed"]["handoff_id"]


@pytest.mark.parametrize("surface", ["json", "interactive"])
@pytest.mark.parametrize("selection", ["seed_id", "stage_launch_seed"])
def test_explicit_delivery_still_refuses_unconfirmed_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], surface: str, selection: Any,
) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_RETAINED_SEED_PLANS", "1")
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    seed = launch_seed_state.stage(record.yaml_path, kind="new", text="must not replay")
    assert seed is not None
    launch_seed_state.take(record.yaml_path, seed_id=seed.seed_id)
    retained = launch_seed_state.peek(record.yaml_path)
    assert retained is not None
    options: dict[str, Any] = {selection: seed.seed_id if selection == "seed_id" else True}
    code, plan = _resume_plan(config, record, monkeypatch, capfd, surface=surface, **options)
    assert code == 3 and "handoff is unconfirmed" in plan["error"]
    assert launch_seed_state.peek(record.yaml_path) == retained


def test_plain_open_retained_handoff_still_revalidates_seed_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import launch_seed_exec

    monkeypatch.setenv("AGENT_WORKTREES_RETAINED_SEED_PLANS", "1")
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    seed = launch_seed_state.stage(record.yaml_path, kind="new", text="must not replay")
    assert seed is not None
    launch_seed_state.take(record.yaml_path, seed_id=seed.seed_id)
    assert resolve_cli.cmd_resolve(_args()) == 0
    captured = capfd.readouterr()
    assert "opening without submitting it again" in captured.err
    assert "must not replay" not in captured.err
    newer = launch_seed_state.stage(record.yaml_path, kind="resume", text="newer intent")
    assert newer is not None
    assert launch_seed_exec._prepare(
        record.yaml_path, ["copilot"], invoke=False, seed_id=None,
        admission_only=True, preserve_seed_id=seed.seed_id,
    ) == 3
    assert launch_seed_state.peek(record.yaml_path) == newer


def test_json_resume_defers_retained_warning_only_when_requested_and_traces_trust_and_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_RETAINED_SEED_PLANS", "1")
    monkeypatch.setenv("AGENT_WORKTREES_DEFER_RETAINED_WARNING", "1")
    monkeypatch.delenv("WORKTREE_VERBOSE", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_LAUNCH_PROGRESS", raising=False)
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    recorded_phases: list[str] = []
    monkeypatch.setattr(
        activity, "log_event",
        lambda kind, **fields: recorded_phases.append(str(fields.get("phase")))
        if kind == "launch_preparation" and fields.get("state") == "finished" else None,
    )
    seed = launch_seed_state.stage(record.yaml_path, kind="new", text="must not replay")
    assert seed is not None
    launch_seed_state.take(record.yaml_path, seed_id=seed.seed_id)

    assert resolve_cli.cmd_resolve(_args()) == 0
    captured = capfd.readouterr()
    assert "opening without submitting it again" not in captured.err
    assert "launch/" not in captured.err
    assert "Preparing launch trust and overlays" in recorded_phases
    assert "Preparing native launch wrapper" in recorded_phases

    # Interactive resolver prints the notice cleanly indented once.
    code, _plan = _resume_plan(
        config, record, monkeypatch, capfd, surface="interactive", preserve_seed_id=seed.seed_id,
    )
    assert code == 0
    interactive_err = capfd.readouterr().err
    assert interactive_err.count("opening without submitting it again") == 1
    assert "   Launch prompt retained; opening without submitting it again." in interactive_err


def test_unqualified_caller_cannot_drop_retained_identity_during_delegation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_RETAINED_SEED_PLANS", raising=False)
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    seed = launch_seed_state.stage(record.yaml_path, kind="new", text="must not replay")
    assert seed is not None
    launch_seed_state.take(record.yaml_path, seed_id=seed.seed_id)
    retained = launch_seed_state.peek(record.yaml_path)
    assert retained is not None
    assert resolve_cli.cmd_resolve(_args()) == 3
    assert "handoff is unconfirmed" in json.loads(capfd.readouterr().out)["error"]
    assert launch_seed_state.peek(record.yaml_path) == retained


@pytest.mark.parametrize("surface", ["json", "interactive"])
def test_delegated_preserved_open_rejects_replacement_before_second_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], surface: str,
) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_RETAINED_SEED_PLANS", "1")
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    seed = launch_seed_state.stage(record.yaml_path, kind="new", text="must not replay")
    assert seed is not None
    launch_seed_state.take(record.yaml_path, seed_id=seed.seed_id)
    code, original = _resume_plan(config, record, monkeypatch, capfd, surface=surface)
    assert code == 0
    replacement = launch_seed_state.stage(record.yaml_path, kind="new", text="replacement")
    assert replacement is not None
    monkeypatch.delenv("AGENT_WORKTREES_RETAINED_SEED_PLANS")
    if surface == "json":
        parser = argparse.ArgumentParser()
        resolve_cli.add_parsers(parser.add_subparsers(dest="command"))
        args = parser.parse_args([
            "resolve", "--json", "--worktree-id", record.worktree_id,
            "--preserve-seed-id", original["seed_preserved_id"],
        ])
        code = resolve_cli.cmd_resolve(args)
        replay = json.loads(capfd.readouterr().out)
    else:
        code, replay = _resume_plan(
            config, record, monkeypatch, capfd, surface=surface,
            preserve_seed_id=original["seed_preserved_id"],
        )
    assert code == 3 and "missing or superseded" in replay["error"]
    assert launch_seed_state.peek(record.yaml_path) == replacement


def test_explicit_preservation_does_not_deliver_a_released_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_RETAINED_SEED_PLANS", raising=False)
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    seed = launch_seed_state.stage(record.yaml_path, kind="new", text="must not replay")
    assert seed is not None
    code, plan = _resume_plan(
        config, record, monkeypatch, capfd, surface="json", preserve_seed_id=seed.seed_id,
    )
    assert code == 0 and plan["seed_preserved_id"] == seed.seed_id and not plan["seed_pending"]
    assert launch_seed_state.peek(record.yaml_path) == seed


@pytest.mark.parametrize("options", [
    {"seed": ""},
    {"seed_id": "delivery"},
    {"worktree_id": None, "new_worktree": True},
    {"preserve_seed_id": ""},
])
def test_preservation_selector_rejects_conflicting_or_empty_requests_before_seed_io(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], options: Any,
) -> None:
    for name in ("peek", "stage", "take"):
        monkeypatch.setattr(launch_seed_state, name, lambda *a, **k: pytest.fail("invalid selector read intent"))
    args = _args()
    args.preserve_seed_id = "retained"
    for name, value in options.items():
        setattr(args, name, value)
    assert resolve_cli.cmd_resolve(args) == 3
    assert "--preserve-seed-id requires" in json.loads(capfd.readouterr().out)["error"]


def test_preservation_selector_rejects_restore_before_process_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    seed = launch_seed_state.stage(record.yaml_path, kind="new", text="must not replay")
    assert seed is not None
    monkeypatch.setattr(
        resolve_cli, "_restore_before_resume", lambda *a: pytest.fail("stale selector reached process recovery"),
    )
    assert resolve_cli.cmd_resolve(_args(
        json=False, restore=True, preserve_seed_id="stale",
    )) == 3
    assert "--preserve-seed-id requires" in json.loads(capfd.readouterr().out)["error"]
    assert launch_seed_state.peek(record.yaml_path) == seed


@pytest.mark.parametrize("surface", ["json", "interactive"])
@pytest.mark.parametrize("verdict", [
    LiveVerdict(active=True, mux_live=True),
    LiveVerdict(active=True, bare=True, live_session_ids=["live"], mux_probe_ok=False, probes_ok=False),
    pytest.param(LiveVerdict(active=False, mux_live=True), id="mux_only"),
    pytest.param(LiveVerdict(active=False, mux_live=True, probes_ok=False), id="mux_only_partial"),
])
def test_preserved_open_reattaches_when_target_becomes_live_between_resolves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], surface: str, verdict: LiveVerdict,
) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_RETAINED_SEED_PLANS", "1")
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory,
    )
    _stub_launch_plumbing(monkeypatch, config)
    seed = launch_seed_state.stage(record.yaml_path, kind="new", text="must not replay")
    assert seed is not None
    launch_seed_state.take(record.yaml_path, seed_id=seed.seed_id)
    retained = launch_seed_state.peek(record.yaml_path)
    assert retained is not None
    code, original = _resume_plan(config, record, monkeypatch, capfd, surface=surface)
    assert code == 0
    monkeypatch.setattr(m.sessions, "verify_worktree_active", lambda *a: verdict)
    for name in ("take", "finish", "restore"):
        monkeypatch.setattr(launch_seed_state, name, lambda *a, **k: pytest.fail("live Open changed prompt custody"))
    code, plan = _resume_plan(
        config, record, monkeypatch, capfd, surface=surface,
        preserve_seed_id=original["seed_preserved_id"],
    )
    assert code == 0 and not plan["seed_pending"] and "--admission-only" in plan["cmd"]
    assert plan["seed_preserved_id"] == seed.seed_id and "--interactive" not in plan["cmd"]
    assert launch_seed_state.peek(record.yaml_path) == retained


@pytest.mark.parametrize("surface", ["json", "interactive"])
@pytest.mark.parametrize("seed_state", ["staged", "unconfirmed_handoff", "legacy_pending"])
def test_native_resume_preserves_existing_staged_seeds_without_consuming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
    surface: str, seed_state: str,
) -> None:
    from agent_worktrees import launch_seed_exec, session_liveness

    monkeypatch.delenv("AGENT_WORKTREES_RETAINED_SEED_PLANS", raising=False)
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path, auto_fast_forward=False)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, codename="already-set",
        pending_seed="queued at creation" if seed_state == "legacy_pending" else None,
    )
    record.head_session = "native-original"
    record.sessions = [tracking.SessionEntry("native-original", record.started_at)]
    tracking.save_record(record, record.yaml_path)
    _stub_launch_plumbing(monkeypatch, config)
    expected_handoff_id = None
    if seed_state != "legacy_pending":
        staged = launch_seed_state.stage(record.yaml_path, kind="new", text="retained creation seed")
        assert staged is not None
        if seed_state == "unconfirmed_handoff":
            receipt = launch_seed_state.take(record.yaml_path, seed_id=staged.seed_id)
            expected_handoff_id = receipt["seed"]["handoff_id"]
    if surface == "json":
        monkeypatch.setattr(m, "_build_launch_cmd", lambda *a, **kw: ["copilot", "--acp", "--stdio"])
        code = resolve_cli.cmd_resolve(_args(
            json=True, dry_run=False, no_fast_forward=True, profile=None,
            no_resume=True, native_resume_session="native-original", no_mux=True,
        ))
        captured = capfd.readouterr()
        payload = json.loads(captured.out)
        plan, stderr = payload.get("launch", payload), captured.err
    else:
        code, plan = _resume_plan(
            config, record, monkeypatch, capfd, surface=surface,
            command=["copilot", "--acp", "--stdio"],
            no_resume=True, native_resume_session="native-original", no_mux=True,
        )
        stderr = capfd.readouterr().err
    saved = launch_seed_state.peek(record.yaml_path)
    assert code == 0 and saved is not None
    assert plan["seed_pending"] is False
    assert plan["seed_preserved_id"] == saved.seed_id
    assert plan["seed_preservation_version"] == 1
    cmd = plan["cmd"]
    assert "--admission-only" in cmd
    assert cmd[cmd.index("--preserve-seed-id") + 1] == saved.seed_id
    assert cmd[cmd.index("--native-resume-session") + 1] == "native-original"
    assert "--interactive" not in cmd
    assert saved.handoff_id == expected_handoff_id
    if seed_state == "unconfirmed_handoff":
        assert "opening without submitting it again" in stderr
    monkeypatch.setattr(sessions, "has_mux_session", lambda *_: False)
    monkeypatch.setattr(session_liveness, "session_liveness", lambda *_: "dead")
    for name in ("take", "finish", "restore"):
        monkeypatch.setattr(
            launch_seed_state, name,
            lambda *a, **k: pytest.fail("native resume must not consume or settle a retained seed"),
        )
    prepared = launch_seed_exec._prepare(
        record.yaml_path, ["copilot", "--acp", "--stdio"],
        invoke=False, seed_id=None, admission_only=True,
        preserve_seed_id=saved.seed_id, native_resume_session="native-original",
    )
    assert isinstance(prepared, launch_seed_exec.PreparedLaunch)
    assert prepared.argv == ["copilot", "--acp", "--stdio"] and prepared.receipt is None
    assert launch_seed_state.peek(record.yaml_path) == saved


@pytest.mark.parametrize("status", ["complete", "completed", "finalized"])
def test_native_resume_fallback_command_executes_for_retained_completed_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
    status: tracking.WorktreeStatus,
) -> None:
    native_id = "11111111-1111-4111-8111-111111111111"
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path, auto_fast_forward=False)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, codename="already-set",
    )
    record.status = status
    record.head_session = native_id
    record.sessions = [tracking.SessionEntry(native_id, record.started_at)]
    tracking.save_record(record, record.yaml_path)
    _stub_launch_plumbing(monkeypatch, config)
    saved = launch_seed_state.stage(record.yaml_path, kind="new", text="retained creation seed")
    assert saved is not None
    before_bytes = launch_seed_state.state_path(record.yaml_path).read_bytes()
    consumer = [sys.executable, "-c", "print('acp-backend-started')"]
    monkeypatch.setattr(m, "_build_launch_cmd", lambda *a, **kw: consumer)
    assert resolve_cli.cmd_resolve(_args(
        no_resume=True, native_resume_session=native_id, no_mux=True,
    )) == 0
    plan = json.loads(capfd.readouterr().out)["launch"]
    assert "--launch-attempt-id" in plan["cmd"] and "--launch-resolution-id" in plan["cmd"]
    copilot_home = tmp_path / "copilot-home"
    (copilot_home / "session-state" / native_id).mkdir(parents=True)
    environment = {
        **os.environ,
        "COPILOT_HOME": str(copilot_home),
        "PYTHONPATH": str(Path(resolve_cli.__file__).resolve().parents[1]),
    }
    admitted = push_timeout.run_bounded(plan["cmd"], cwd=None, timeout=15, env=environment)
    assert admitted.returncode == 0, admitted.stderr
    assert admitted.stdout.strip() == "acp-backend-started"
    assert launch_seed_state.state_path(record.yaml_path).read_bytes() == before_bytes
    assert launch_seed_state.peek(record.yaml_path) == saved


def test_native_resume_fallback_command_refuses_post_resolve_terminal_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    native_id = "11111111-1111-4111-8111-111111111111"
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path, auto_fast_forward=False)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, codename="already-set",
    )
    record.head_session = native_id
    record.sessions = [tracking.SessionEntry(native_id, record.started_at)]
    tracking.save_record(record, record.yaml_path)
    _stub_launch_plumbing(monkeypatch, config)
    consumer = [sys.executable, "-c", "print('acp-backend-started')"]
    monkeypatch.setattr(m, "_build_launch_cmd", lambda *a, **kw: consumer)
    assert resolve_cli.cmd_resolve(_args(
        no_resume=True, native_resume_session=native_id, no_mux=True,
    )) == 0
    plan = json.loads(capfd.readouterr().out)["launch"]
    updated = tracking.load_record(record.yaml_path)
    updated.status = "finalized"
    tracking.save_record(updated, record.yaml_path)
    copilot_home = tmp_path / "copilot-home"
    (copilot_home / "session-state" / native_id).mkdir(parents=True)
    environment = {
        **os.environ,
        "COPILOT_HOME": str(copilot_home),
        "PYTHONPATH": str(Path(resolve_cli.__file__).resolve().parents[1]),
    }
    refused = push_timeout.run_bounded(plan["cmd"], cwd=None, timeout=15, env=environment)
    assert refused.returncode == 3
    assert "acp-backend-started" not in refused.stdout


@pytest.mark.parametrize("corruption", ["missing", "invalid_json", "wrong_schema"])
def test_native_resume_fallback_command_refuses_missing_or_malformed_resolution_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
    corruption: str,
) -> None:
    native_id = "11111111-1111-4111-8111-111111111111"
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path, auto_fast_forward=False)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, codename="already-set",
    )
    record.status = "finalized"
    record.head_session = native_id
    record.sessions = [tracking.SessionEntry(native_id, record.started_at)]
    tracking.save_record(record, record.yaml_path)
    _stub_launch_plumbing(monkeypatch, config)
    consumer = [sys.executable, "-c", "print('acp-backend-started')"]
    monkeypatch.setattr(m, "_build_launch_cmd", lambda *a, **kw: consumer)
    assert resolve_cli.cmd_resolve(_args(
        no_resume=True, native_resume_session=native_id, no_mux=True,
    )) == 0
    plan = json.loads(capfd.readouterr().out)["launch"]
    cmd = plan["cmd"]
    attempt_id = cmd[cmd.index("--launch-attempt-id") + 1]
    resolution_id = cmd[cmd.index("--launch-resolution-id") + 1]
    snapshot = directory / "launch-attempts" / attempt_id / f"{resolution_id}.planned-status.json"
    assert snapshot.is_file()
    if corruption == "missing":
        snapshot.unlink()
    elif corruption == "invalid_json":
        snapshot.write_text("{not-json", encoding="utf-8")
    else:
        snapshot.write_text('{"version": 2, "status": "finalized"}\n', encoding="utf-8")
    copilot_home = tmp_path / "copilot-home"
    (copilot_home / "session-state" / native_id).mkdir(parents=True)
    environment = {
        **os.environ,
        "COPILOT_HOME": str(copilot_home),
        "PYTHONPATH": str(Path(resolve_cli.__file__).resolve().parents[1]),
    }
    refused = push_timeout.run_bounded(cmd, cwd=None, timeout=15, env=environment)
    assert refused.returncode == 3
    assert "acp-backend-started" not in refused.stdout


@pytest.mark.parametrize("transition", [False, True])
def test_non_json_require_launch_attempt_native_resume_preserves_status_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
    transition: bool,
) -> None:
    from uuid import uuid4
    from agent_worktrees import output

    native_id = "11111111-1111-4111-8111-111111111111"
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path, auto_fast_forward=False)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, codename="already-set",
    )
    record.status = "active" if transition else "finalized"
    record.head_session = native_id
    record.sessions = [tracking.SessionEntry(native_id, record.started_at)]
    tracking.save_record(record, record.yaml_path)
    _stub_launch_plumbing(monkeypatch, config)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(tracking, "stamp_mux_live", lambda *a, **kw: None)
    monkeypatch.setattr(tracking, "stamp_bound_live", lambda *a, **kw: None)
    consumer = [sys.executable, "-c", "print('acp-backend-started')"]
    monkeypatch.setattr(m, "_build_launch_cmd", lambda *a, **kw: consumer)
    monkeypatch.setattr(m, "_emit_plan", output._json_output)
    attempt_id = uuid4().hex
    assert resolve_cli.cmd_resolve(_args(
        json=False, dry_run=False, no_fast_forward=True, profile=None,
        no_resume=True, native_resume_session=native_id, no_mux=True,
        require_launch_attempt=True, launch_attempt_id=attempt_id,
    )) == 0
    plan = json.loads(capfd.readouterr().out)
    assert plan["launch_attempt_id"] == attempt_id
    cmd = plan["cmd"]
    assert cmd.count("--launch-attempt-id") == 1 and cmd.count("--launch-resolution-id") == 1
    if transition:
        updated = tracking.load_record(record.yaml_path)
        updated.status = "finalized"
        tracking.save_record(updated, record.yaml_path)
    copilot_home = tmp_path / "copilot-home"
    (copilot_home / "session-state" / native_id).mkdir(parents=True)
    environment = {
        **os.environ,
        "COPILOT_HOME": str(copilot_home),
        "PYTHONPATH": str(Path(resolve_cli.__file__).resolve().parents[1]),
    }
    outcome = push_timeout.run_bounded(cmd, cwd=None, timeout=15, env=environment)
    if transition:
        assert outcome.returncode == 3
        assert "acp-backend-started" not in outcome.stdout
    else:
        assert outcome.returncode == 0, outcome.stderr
        assert outcome.stdout.strip() == "acp-backend-started"


@pytest.mark.parametrize("surface", ["json", "interactive"])
def test_native_resume_with_staged_seed_still_refuses_live_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
    surface: str,
) -> None:
    directory = cfg.project_dir("demo-repo") / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: directory)
    config = _create_config(tmp_path, auto_fast_forward=False)
    record = create_new_record(
        "wt-a", "worktree/wt-a", str(tmp_path / "wt-a"), "demo-repo", "test",
        config.platform, directory, codename="already-set",
    )
    _stub_launch_plumbing(monkeypatch, config)
    saved = launch_seed_state.stage(record.yaml_path, kind="new", text="retained creation seed")
    assert saved is not None
    monkeypatch.setattr(m.sessions, "verify_worktree_active", lambda *a: LiveVerdict(active=True))
    code, plan = _resume_plan(
        config, record, monkeypatch, capfd, surface=surface,
        no_resume=True, native_resume_session="native-original", no_mux=True,
    )
    assert code == 3 and "cold-start-only" in plan["error"]
    assert launch_seed_state.peek(record.yaml_path) == saved
