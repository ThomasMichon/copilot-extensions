"""Launch preparation and retired instruction-copy cleanup boundaries."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import cast

import pytest

from agent_worktrees import context_cli, knowledge_plugins, local_cache_refresh as lcr
from agent_worktrees import config as cfg, resolve_cli, static_instructions as static

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
]


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True, capture_output=True)
    return path


def test_refresh_removes_retired_copies_and_stays_ready(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(tmp_path / "repo")
    copy = root / static.NAMESPACE / "demo" / "plugin" / "rule.local.instructions.md"
    copy.parent.mkdir(parents=True)
    copy.write_text("retired\n", encoding="utf-8")
    exclude = root / ".git" / "info" / "exclude"
    exclude.write_text(f"keep\n{static.EXCLUDE_RULE}\n", encoding="utf-8")

    result = lcr.refresh_local_cache(root / "nested-cwd", timeout=None)

    assert result.status == "ready" and result.removed == 1 and not result.warnings
    assert not (root / static.NAMESPACE).exists()
    assert exclude.read_text(encoding="utf-8") == "keep\n"
    assert "1 removed" in capsys.readouterr().err
    assert lcr.refresh_local_cache(root).status == "ready"


def test_cleanup_failure_is_a_warning_not_a_launch_blocker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path / "repo")
    monkeypatch.setattr(static, "cleanup", lambda *a, **kw: static.CleanupResult(failures=["denied"]))
    monkeypatch.setattr(lcr, "prepare_tool_roster", lambda *a, **kw: None)
    result = lcr.prepare_for_launch(root)
    assert result.status == "ready" and result.warnings == 1 and "denied" in result.detail
    assert not result.tool_roster_blocked


def test_dry_run_and_sessionstart_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path / "repo")
    assert lcr.prepare_for_launch(root, dry_run=True).status == "skipped"
    monkeypatch.setattr(lcr, "_queue_refresh", lambda _: lcr.RefreshResult("queued"))
    assert "queued" in lcr.sessionstart_diagnostic(str(root), deadline=time.time() + 2)
    assert "skipped" in lcr.sessionstart_diagnostic(str(root), deadline=time.time() - 1)


def test_composition_failure_reports_degradation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(tmp_path / "repo")
    monkeypatch.setattr(lcr, "prepare_tool_roster", lambda *a, **kw: None)

    def fail(**kwargs: object) -> None:
        raise knowledge_plugins.KnowledgePluginError("incomplete paired settings")

    monkeypatch.setattr(knowledge_plugins, "compose_from_pair", fail)
    result = lcr.prepare_for_launch(root, compose_pair=True)
    assert result.status == "failed"
    assert "incomplete paired settings" in capsys.readouterr().err


@pytest.mark.parametrize("status,code", [("ready", 0), ("failed", 3)])
def test_prepare_projections_flag_remains_a_compatible_preparation_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: lcr.RefreshStatus, code: int) -> None:
    calls: list[str] = []

    def prepare(root: str) -> lcr.RefreshResult:
        calls.append(root)
        return lcr.RefreshResult(status)

    monkeypatch.setattr(knowledge_plugins, "compose", lambda harness, knowledge: {"action": "composed"})
    monkeypatch.setattr(lcr, "prepare_for_launch", prepare)
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    assert context_cli.cmd_knowledge_dispatch([
        "compose-plugins", "--harness-path", str(harness), "--knowledge-path", str(knowledge),
        "--prepare-projections", "--json",
    ]) == code
    assert calls == [str(harness)]
    assert json.loads(capsys.readouterr().out)["projections"]["status"] == status

@pytest.mark.parametrize("deferred", [False, True])
def test_json_base_defers_only_for_outer_launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], deferred: bool) -> None:
    events: list[str] = []
    config = SimpleNamespace(default_repo=SimpleNamespace(anchor=str(tmp_path)))
    state = SimpleNamespace(
        load_config=lambda: config, requested_machine=None, use_base=True, use_new=False,
        args=argparse.Namespace(dry_run=False, defer_projections=deferred),
    )
    monkeypatch.setattr(resolve_cli, "_validate_profile_assignment_config", lambda config: None)
    monkeypatch.setattr(resolve_cli, "_preflight_launch", lambda *a: SimpleNamespace(error=None))
    monkeypatch.setattr(lcr, "prepare_for_launch", lambda root, **kw: events.append("copy"))

    def build_command(*_args: object, **_kwargs: object) -> list[str]:
        events.append("command")
        return ["copilot"]

    monkeypatch.setattr(resolve_cli, "_build_launch_cmd", build_command)
    monkeypatch.setattr(resolve_cli, "_repo_session_env", lambda *a: {})
    monkeypatch.setattr(resolve_cli, "_build_env", lambda *a, **kw: {})
    assert resolve_cli._resolve_json_mode(cast(resolve_cli.ResolveCommandState, state)) == 0
    assert events == (["command"] if deferred else ["copy", "command"])
    assert json.loads(capfd.readouterr().out)["action"] == "exec"


@pytest.mark.parametrize("deferred,dry_run", [(False, False), (True, False), (False, True)])
def test_interactive_base_prepares_before_emitting_direct_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deferred: bool, dry_run: bool) -> None:
    from agent_worktrees import resolve_launch_cli as launch

    config = SimpleNamespace(default_repo=SimpleNamespace(anchor=str(tmp_path)))
    args = argparse.Namespace(dry_run=dry_run, defer_projections=deferred)
    events: list[str] = []
    monkeypatch.setattr(launch, "_dispatch_validate_profile_assignment_config", lambda config: None)
    monkeypatch.setattr(launch, "_preflight_launch", lambda *a: SimpleNamespace(error=None))
    monkeypatch.setattr(launch, "_build_launch_cmd", lambda *a, **kw: ["copilot"])
    monkeypatch.setattr(launch, "_build_env", lambda *a, **kw: {})
    monkeypatch.setattr(launch, "_repo_session_env", lambda *a: {})
    monkeypatch.setattr(launch, "_emit_plan", lambda plan: events.append("plan"))
    monkeypatch.setattr(lcr, "prepare_for_launch", lambda root, **kw: events.append("copy"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert launch._resolve_base_repo(cast(cfg.Config, config), args) == 0
    assert events == (["plan"] if deferred or dry_run else ["copy", "plan"])


@pytest.mark.guard
def test_launcher_deferral_and_final_batch_order() -> None:
    root = Path(__file__).resolve().parents[3]
    for name, defer, final, mux in (
        ("launch-session.ps1", "$env:AGENT_WORKTREES_DEFER_PROJECTIONS = '1'", "'--prepare-projections'", "# Apply environment"),
        ("launch-session.sh", 'AGENT_WORKTREES_DEFER_PROJECTIONS=1 "$PYTHON"', "--prepare-projections --json", "# ── tmux"),
    ):
        text = (root / "worktree-manager" / "bin" / name).read_text(encoding="utf-8-sig")
        assert text.index(defer) < text.index(final) < text.index(mux)
        assert text.count(final) == 1
