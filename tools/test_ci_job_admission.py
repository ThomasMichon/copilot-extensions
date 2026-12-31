"""Pure impact and real pinned-Git contracts for pre-runner CI admission."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ci_job_admission as admission  # noqa: E402


@pytest.mark.parametrize("path,expected", [
    ("efforts/active/example/README.md", (False, False, False)),
    ("visions/example/README.md", (False, False, False)),
    ("docs/pipelines.md", (False, False, False)),
    ("README.md", (False, False, False)),
    ("fleet-manager/src/fleet_manager/planning.py", (True, False, False)),
    ("worktree-manager/src/worktree_manager/picker.py", (False, True, False)),
    ("services/dispatch/pyproject.toml", (False, False, True)),
    ("plugins/agent-dispatch/src/agent_dispatch/serve.py", (False, True, True)),
    ("plugins/agent-dispatch/pivots/workers-config.json", (False, True, True)),
    ("plugins/agent-worktrees/src/agent_worktrees/picker.py", (False, True, False)),
    ("plugins/agent-bridge/src/agent_bridge/client.py", (False, True, False)),
    ("plugins/future-plugin/pivots/manifest.json", (False, True, False)),
    ("services/index/src/service.py", (False, False, False)),
    ("libs/agent-procutil/src/agent_procutil/__init__.py", (True, True, True)),
    ("libs/new-transitive-dependency/pyproject.toml", (True, True, True)),
    ("tools/run-standalone-tests.py", (True, True, True)),
    ("tools/materialize_main.py", (True, True, True)),
    ("tools/ci_job_admission.py", (True, True, True)),
    (".github/workflows/ci.yml", (True, True, True)),
    (".github/actions/future-policy/action.yml", (True, True, True)),
    ("TESTING.md", (True, True, True)),
    ("docs/testing/focused-packet-catalog.md", (True, True, True)),
    ("pyproject.toml", (True, True, True)),
    ("conftest.py", (True, True, True)),
    ("efforts/active/example/artifacts/probe.py", (True, True, True)),
    ("docs/fixture.json", (True, True, True)),
    ("new-consumer/src/main.py", (True, True, True)),
    ("unrelated/fleet-manager/src/main.py", (True, True, True)),
])
def test_dependency_and_unknown_paths(path: str, expected: tuple[bool, bool, bool]) -> None:
    result = admission.select_jobs([path], event="pull_request")
    assert (result.fleet, result.manager, result.dispatch) == expected
    assert result.outputs().splitlines()[0] == "admission_validated=true"
    assert result.chat is all(expected)


@pytest.mark.parametrize("path", [
    "services/chat/pyproject.toml",
    "services/chat/src/agent_chat_service/store.py",
    "services/chat/tests/test_store.py",
])
def test_chat_core_selects_only_its_own_standalone_family(path: str) -> None:
    result = admission.select_jobs([path], event="pull_request")
    assert (result.fleet, result.manager, result.dispatch, result.chat) == (False, False, False, True)
    assert "chat_contracts=true" in result.outputs()


@pytest.mark.parametrize("event", ["push", "workflow_dispatch", "repository_dispatch", "future-event"])
def test_non_pr_events_keep_full_coverage(event: str) -> None:
    assert admission.select_jobs([], event=event) == admission.Admission(
        True, True, True, "full-event", chat=True,
    )


@pytest.mark.parametrize("path", ["", "../outside", "/outside", "a//b", "a/./b", "a\\b", "a\nb", "C:/x"])
def test_ambiguous_paths_fail_instead_of_emitting_empty_success(path: str) -> None:
    with pytest.raises(ValueError, match="repository-relative"):
        admission.select_jobs([path], event="pull_request")


@pytest.mark.parametrize("widening", ["libs/shared/source.py", "new-consumer/source.py", "TESTING.md"])
@pytest.mark.parametrize("invalid_first", [False, True])
def test_widening_never_short_circuits_validation(widening: str, invalid_first: bool) -> None:
    paths = ["../invalid.py", widening] if invalid_first else [widening, "../invalid.py"]
    with pytest.raises(ValueError, match="repository-relative"):
        admission.select_jobs(iter(paths), event="pull_request")


def test_union_and_verified_empty_diff() -> None:
    selected = admission.select_jobs(
        ["worktree-manager/pyproject.toml", "fleet-manager/tests/test_plan.py"], event="pull_request",
    )
    assert (selected.fleet, selected.manager, selected.dispatch) == (True, True, False)
    empty = admission.select_jobs([], event="pull_request")
    assert (empty.fleet, empty.manager, empty.dispatch) == (False, False, False)


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=", *args],
        capture_output=True, text=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_actual_cli_uses_pinned_diff_and_refuses_unavailable_evidence(tmp_path: Path) -> None:
    git(tmp_path, "-c", "init.templateDir=", "init", "-q")
    git(tmp_path, "config", "user.name", "CI fixture")
    git(tmp_path, "config", "user.email", "ci@example.com")
    doc = tmp_path / "efforts" / "example.md"
    doc.parent.mkdir()
    doc.write_text("initial\n", encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    doc.write_text("proposal\n", encoding="utf-8")
    git(tmp_path, "commit", "-qam", "docs only")
    head = git(tmp_path, "rev-parse", "HEAD")
    source = tmp_path / "fleet-manager" / "source.py"
    source.parent.mkdir()
    source.write_text("pass\n", encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "later unrelated checkout")
    selected = admission.select_jobs(admission.changed_paths(tmp_path, base, head), event="pull_request")
    assert not selected.fleet  # the current checkout is not the requested PR head
    result = subprocess.run(
        [sys.executable, str(Path(admission.__file__)), "--event", "pull_request",
         "--base", "0" * 40, "--head", head, "--repository", str(tmp_path)],
        capture_output=True, text=True, timeout=40,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 1
    assert "cannot establish changed-path admission" in result.stderr
    assert "admission_validated" not in result.stdout
    moved = tmp_path / "worktree-manager" / "source.py"
    moved.parent.mkdir()
    before_move = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "mv", str(source), str(moved))
    git(tmp_path, "commit", "-qm", "move across consumers")
    paths = admission.changed_paths(tmp_path, before_move, git(tmp_path, "rev-parse", "HEAD"))
    assert set(paths) == {"fleet-manager/source.py", "worktree-manager/source.py"}
    selected = admission.select_jobs(paths, event="pull_request")
    assert selected.fleet and selected.manager and not selected.dispatch


def test_incomplete_commit_ids_are_not_accepted(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="full base and head"):
        admission.changed_paths(tmp_path, "HEAD", "0" * 40)
