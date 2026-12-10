"""Cold capability checks must use the incoming executor, not the bootstrap kit."""
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

import onboard


def test_fresh_clone_resolves_remote_branch_and_refuses_ambiguous_tag(tmp_path: Path) -> None:
    from worktree_manager.bootstrap_harness import _git

    source, clone = tmp_path / "source", tmp_path / "clone"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    _git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "baseline")
    _git(source, "checkout", "-qb", "topic")
    _git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "topic")
    tip = _git(source, "rev-parse", "HEAD")
    _git(source, "checkout", "-q", "main")
    _git(tmp_path, "clone", "-q", "--no-checkout", str(source), str(clone))
    assert onboard.resolve_commit(clone, "topic") == tip
    _git(clone, "tag", "topic", "HEAD")
    with pytest.raises(ValueError, match="Ambiguous"):
        onboard.resolve_commit(clone, "topic")
    assert onboard.resolve_commit(clone, "refs/heads/topic") == tip
    assert onboard.resolve_commit(clone, "refs/tags/topic") == _git(source, "rev-parse", "HEAD")


def test_select_each_harness_independently(tmp_path: Path) -> None:
    anchors = {name: tmp_path / name for name in ("default", "other", "bound")}
    choices = [("explicit", "example/one"), ("portable", "example/two"), ("local", "retained")]
    with patch("worktree_manager.bootstrap_harness._git", return_value=""), patch(
        "worktree_manager.bootstrap_pairing.select", side_effect=choices,
    ) as select:
        result = onboard.selected_companions(tmp_path, "default", anchors, "example/one", tmp_path)
    assert result == {"default": "example/one", "other": "example/two"}
    assert [(call.args[0].parent.name, call.args[2]) for call in select.call_args_list] == [
        ("default", "example/one"), ("other", None), ("bound", None),
    ]


@pytest.mark.parametrize("exit_code", [0, 1])
def test_probe_uses_incoming_environment(tmp_path: Path, exit_code: int) -> None:
    python = tmp_path / "executor" / "python"
    env = {"UV_OFFLINE": "1"}
    with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], exit_code)) as run:
        if exit_code:
            with pytest.raises(RuntimeError, match="no app slots staged"):
                onboard.require_onboarding(python, env)
        else:
            onboard.require_onboarding(python, env)
        assert run.call_args.args[0][:3] == [str(python), "-I", "-B"]
        assert run.call_args.kwargs["env"] == env
        assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("remote", [
    "https://github.com/example/knowledge",
    "https://dev.azure.com/example/project/_git/knowledge",
])
def test_selected_repository_needs_no_visibility_api(tmp_path: Path, remote: str) -> None:
    (tmp_path / "registry").mkdir()
    argv = ["onboard", "--root", str(tmp_path), "--workspace", str(tmp_path),
            "--srcroot", str(tmp_path), "--knowledge-repo", remote]
    with patch("sys.argv", argv), \
            patch("worktree_manager.bootstrap_harness.refresh_registrations", return_value=tmp_path), \
            patch("worktree_manager.registered_suite.registrations", return_value=("h", {"h": tmp_path})), \
            patch.object(onboard, "selected_companions", return_value={"h": remote}), \
            patch.object(subprocess, "run", side_effect=AssertionError("unexpected provider lookup")), \
            patch("worktree_manager.runtime_source_repository.read", side_effect=LookupError("source selection")), \
            pytest.raises(LookupError, match="source selection"):
        onboard.main()


def test_onboard_refuses_raw_source_commit_before_release_preparation(tmp_path: Path) -> None:
    from worktree_manager import promoted_footprint
    from worktree_manager.bootstrap_harness import _git

    source = tmp_path / "source-repo"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    _git(source, "config", "user.name", "Fixture")
    _git(source, "config", "user.email", "fixture@example.invalid")
    (source / ".changefiles").mkdir()
    (source / ".changefiles" / "raw.json").write_text("{}", encoding="utf-8")
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "unpromoted dev tree")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    argv = ["onboard", "--root", str(root), "--workspace", str(workspace), "--srcroot", str(tmp_path)]

    def fake_clone(_cwd: Path, *args: str) -> str:
        if args and args[0] == "clone":
            return _git(workspace, "clone", "--no-checkout", "--no-recurse-submodules", "--", str(source), args[-1])
        return _git(_cwd, *args)

    with patch("sys.argv", argv), \
            patch("worktree_manager.runtime_source_repository.read", return_value={
                "repository": "https://github.com/example/suite.git",
                "repository_kind": "remote",
                "reference": "main",
            }), \
            patch("worktree_manager.bootstrap_harness._git", side_effect=fake_clone), \
            pytest.raises(promoted_footprint.PromotedFootprintError, match="raw source footprint"):
        onboard.main()


def test_onboard_registered_checkout_restores_github_origin(tmp_path: Path) -> None:
    import json
    from worktree_manager import harness_state, promoted_footprint
    from worktree_manager.bootstrap_harness import _git

    source = tmp_path / "registered-promoted"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    _git(source, "config", "user.name", "Fixture")
    _git(source, "config", "user.email", "fixture@example.invalid")
    _git(source, "remote", "add", "origin", "https://github.com/example/suite.git")
    _git(source, "commit", "-q", "--allow-empty", "-m", "main before")
    before_sha = _git(source, "rev-parse", "HEAD")
    state_file = source / promoted_footprint.PIPELINE_STATE_PATH
    state_file.parent.mkdir(parents=True)
    dev_head = "a" * 40
    state_file.write_text(
        json.dumps({
            "schema": promoted_footprint.PIPELINE_STATE_SCHEMA,
            "version": 1,
            "paused": False,
            "pause_reason": None,
            "last_promotion": {
                "dev_head": dev_head,
                "main_before": before_sha,
                "release_id": dev_head,
                "tag": f"promote-dev-{dev_head}",
            },
        }),
        encoding="utf-8",
    )
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "promoted main")

    root = tmp_path / "root"
    registry = root / "registry"
    registry.mkdir(parents=True)
    platform_key = harness_state._exact_platform_key()
    (registry / "repos.yaml").write_text(
        json.dumps({"repos": {"suite-promoted": {"class": "reference", platform_key: str(source)}}}),
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    argv = ["onboard", "--root", str(root), "--workspace", str(workspace), "--srcroot", str(tmp_path)]

    with patch("sys.argv", argv), \
            patch("worktree_manager.bootstrap_harness.refresh_registrations", return_value=None), \
            patch("worktree_manager.runtime_source_repository.read", return_value={
                "repository": "suite-promoted",
                "repository_kind": "registered",
                "reference": "main",
            }), \
            patch("bootstrap_manager_release.prepare", side_effect=RuntimeError("stop-after-clone")), \
            pytest.raises(RuntimeError, match="stop-after-clone"):
        onboard.main()

    assert _git(workspace / "source", "remote", "get-url", "origin") == "https://github.com/example/suite"


def test_onboard_registered_detached_checkout_uses_validated_commit_not_main(tmp_path: Path) -> None:
    import json
    from worktree_manager import harness_state, promoted_footprint
    from worktree_manager.bootstrap_harness import _git

    source = tmp_path / "registered-detached"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    _git(source, "config", "user.name", "Fixture")
    _git(source, "config", "user.email", "fixture@example.invalid")
    _git(source, "remote", "add", "origin", "https://github.com/example/suite.git")
    _git(source, "commit", "-q", "--allow-empty", "-m", "main before")
    before_sha = _git(source, "rev-parse", "HEAD")
    state_file = source / promoted_footprint.PIPELINE_STATE_PATH
    state_file.parent.mkdir(parents=True)
    dev_head = "a" * 40
    state_file.write_text(
        json.dumps({
            "schema": promoted_footprint.PIPELINE_STATE_SCHEMA,
            "version": 1,
            "paused": False,
            "pause_reason": None,
            "last_promotion": {
                "dev_head": dev_head,
                "main_before": before_sha,
                "release_id": dev_head,
                "tag": f"promote-dev-{dev_head}",
            },
        }),
        encoding="utf-8",
    )
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "promoted commit A")
    promoted_a = _git(source, "rev-parse", "HEAD")
    # Advance local main to an unpromoted commit B, then detach HEAD back to promoted commit A.
    (source / "extra.txt").write_text("unpromoted main tip\n", encoding="utf-8")
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "unpromoted main tip B")
    _git(source, "checkout", "-q", "--detach", promoted_a)

    root = tmp_path / "root"
    registry = root / "registry"
    registry.mkdir(parents=True)
    platform_key = harness_state._exact_platform_key()
    (registry / "repos.yaml").write_text(
        json.dumps({"repos": {"suite-detached": {"class": "reference", platform_key: str(source)}}}),
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    argv = ["onboard", "--root", str(root), "--workspace", str(workspace), "--srcroot", str(tmp_path)]
    captured: list[str] = []

    def capture_prepare(_checkout: Path, commit: str, *_args: object) -> Path:
        captured.append(commit)
        raise RuntimeError("stop-after-select")

    with patch("sys.argv", argv), \
            patch("worktree_manager.bootstrap_harness.refresh_registrations", return_value=None), \
            patch("worktree_manager.runtime_source_repository.read", return_value={
                "repository": "suite-detached",
                "repository_kind": "registered",
                "requested_reference": None,
                "reference": "main",
            }), \
            patch("bootstrap_manager_release.prepare", side_effect=capture_prepare), \
            pytest.raises(RuntimeError, match="stop-after-select"):
        onboard.main()

    assert captured == [promoted_a]
    assert _git(workspace / "source", "remote", "get-url", "origin") == "https://github.com/example/suite"
