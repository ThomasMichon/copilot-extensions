"""Tests for explicit managed-worktree removal."""

from __future__ import annotations

import argparse
import types
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_worktrees import __main__ as cli
from agent_worktrees import git_ops
from agent_worktrees import tracking


@pytest.fixture(autouse=True)
def receiving_project_authority(monkeypatch, tmp_path):
    config = _config(tmp_path / "receiving")

    def load_project_config(project, *, include_control_plane_related_pr=True):
        return cli.cfg.load_config()

    monkeypatch.setattr(
        cli.cfg, "load_config",
        lambda *, include_control_plane_related_pr=True: config,
    )
    monkeypatch.setattr(cli.cfg, "load_project_config", load_project_config)
    monkeypatch.setattr(cli.cfg, "load_machines_yaml", lambda anchor, **_kwargs: {})


@pytest.mark.guard
@pytest.mark.parametrize("include_control_plane_related_pr", [False, True])
def test_receiving_project_authority_accepts_overlay_scope(
    include_control_plane_related_pr,
):
    assert cli.cfg.load_project_config(
        "demo", include_control_plane_related_pr=include_control_plane_related_pr,
    ) is cli.cfg.load_config()


def _record(tmp_path: Path) -> tuple[tracking.WorktreeRecord, Path]:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    record = tracking.WorktreeRecord(
        worktree_id="managed-1",
        branch="worktree/managed-1",
        worktree_path=str(worktree),
        repo="demo",
        machine="machine",
        platform="windows",
        started_at="2026-09-01T00:00:00",
        last_resumed_at="2026-09-01T00:00:00",
        resume_count=0,
        title=None,
        status="finalized",
        completed_at=None,
        sessions=[],
        prs=[],
        kind="bridge",
    )
    tracking_dir = tmp_path / "tracking"
    tracking_dir.mkdir()
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    return record, tracking_dir


def _config(tmp_path: Path):
    anchor = tmp_path / "anchor"
    anchor.mkdir(parents=True, exist_ok=True)
    return cli.cfg.Config(
        srcroot=str(tmp_path), machine="machine", platform="windows", repo_name="demo",
        repos={"demo": cli.cfg.RepoConfig(
            anchor=str(anchor), remote="origin", default_branch="master",
            worktree_root=str(tmp_path / "worktree_root"),
        )},
    )


def test_remove_system_waits_for_same_worktree_launch_even_with_force(tmp_path, monkeypatch):
    from agent_worktrees import managed_worktree_guard, worktree_lifecycle

    record, tracking_dir = _record(tmp_path)
    path = tracking_dir / f"{record.worktree_id}.yaml"
    before = path.read_bytes()
    remove = types.SimpleNamespace(called=False)

    def forbidden(*args, **kwargs):
        remove.called = True
        pytest.fail("Removal crossed an active launch")

    real_guard = worktree_lifecycle.guard
    monkeypatch.setattr(worktree_lifecycle, "guard", lambda p: real_guard(p, timeout=0))
    config = _config(tmp_path)
    with real_guard(path):
        result = managed_worktree_guard.perform(
            record.worktree_id, path, config, force=True,
            remove_fn=forbidden, tracking_path=tracking_dir,
        )
    assert not result.ok and not remove.called
    assert path.read_bytes() == before
    assert Path(record.worktree_path).exists()
    assert not (Path(config.default_repo.worktree_root) / ".finalize.lock").exists()


def test_remove_system_retains_record_when_worktree_removal_fails(
    tmp_path,
):
    record, tracking_dir = _record(tmp_path)
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=True)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.sessions.kill_tmux_session"), \
         patch(
             "agent_worktrees.git_ops.list_worktree_paths",
             return_value=[record.worktree_path],
         ), \
         patch("agent_worktrees.git_ops.remove_worktree", return_value=False), \
         patch("agent_worktrees.output._json_output") as json_output, \
         patch(
             "agent_worktrees.output._json_error",
             side_effect=lambda message, exit_code=1: (
                 json_output({"version": 1, "error": message}),
                 exit_code,
             )[1],
         ):
        result = cli.cmd_remove_system(args)

    assert result == 1
    payload = json_output.call_args.args[0]
    assert "worktree remove failed" in payload["error"]
    assert "tracking record retained for retry" in payload["error"]
    assert (tracking_dir / "managed-1.yaml").exists()
    assert Path(record.worktree_path).exists()


def test_remove_system_deletes_record_after_worktree_removal_succeeds(
    tmp_path,
):
    record, tracking_dir = _record(tmp_path)
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=True)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.sessions.kill_tmux_session"), \
         patch("agent_worktrees.git_ops.list_worktree_paths"), \
         patch("agent_worktrees.git_ops.remove_worktree", return_value=True), \
         patch("agent_worktrees.git_ops.git") as git, \
         patch("agent_worktrees.disposition_history.remove"), \
         patch("agent_worktrees.activity.log_event"), \
         patch("agent_worktrees.output._json_output") as json_output:
        git.return_value.returncode = 0
        git.return_value.stdout = "0"
        result = cli.cmd_remove_system(args)

    assert result == 0
    json_output.assert_called_once_with({"removed": "managed-1"})
    assert not (tracking_dir / "managed-1.yaml").exists()


def test_remove_system_deletes_unregistered_leftover_and_record(
    tmp_path,
):
    record, tracking_dir = _record(tmp_path)
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=True)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.sessions.kill_tmux_session"), \
         patch("agent_worktrees.git_ops.list_worktree_paths", return_value=[]), \
         patch(
             "agent_worktrees.git_ops.remove_worktree",
             return_value=False,
         ) as remove_worktree, \
         patch("agent_worktrees.git_ops.git") as git, \
         patch("agent_worktrees.disposition_history.remove"), \
         patch("agent_worktrees.activity.log_event"), \
         patch("agent_worktrees.output._json_output"):
        git.return_value.returncode = 0
        git.return_value.stdout = "0"
        result = cli.cmd_remove_system(args)

    assert result == 0
    remove_worktree.assert_called_once_with(
        str(tmp_path / "anchor"),
        record.worktree_path,
    )
    assert not Path(record.worktree_path).exists()
    assert not (tracking_dir / "managed-1.yaml").exists()


def test_remove_system_preserves_unregistered_nonempty_path(
    tmp_path,
):
    record, tracking_dir = _record(tmp_path)
    data = Path(record.worktree_path) / "keep.txt"
    data.write_text("unrelated data", encoding="utf-8")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.sessions.kill_tmux_session"), \
         patch("agent_worktrees.git_ops.remove_worktree", return_value=False), \
         patch("agent_worktrees.git_ops.list_worktree_paths", return_value=[]), \
         patch("agent_worktrees.output._json_output"):
        result = cli.cmd_remove_system(args)

    assert result == 1
    assert data.read_text(encoding="utf-8") == "unrelated data"
    assert (tracking_dir / "managed-1.yaml").exists()


def test_managed_gc_uses_non_force_removal_for_registered_worktree(
    tmp_path,
):
    record, tracking_dir = _record(tmp_path)
    record.branch = ""
    repo = _config(tmp_path).default_repo

    with patch("agent_worktrees.sessions.has_mux_session", return_value=False), \
         patch(
             "agent_worktrees.sessions.scan_sessions_fast",
             return_value=types.SimpleNamespace(active_sessions={}),
         ), \
         patch(
             "agent_worktrees.git_ops.list_worktree_paths",
             return_value=[record.worktree_path],
         ), \
         patch("agent_worktrees.git_ops.git") as git, \
         patch("agent_worktrees.disposition_history.remove"):
        git.return_value.returncode = 0
        removed, warnings = cli._remove_managed_worktree(
            record,
            repo,
            tracking_dir,
        )

    assert removed is True
    assert warnings == []
    worktree_remove = git.call_args_list[0]
    assert worktree_remove.args[:3] == (
        "worktree",
        "remove",
        record.worktree_path,
    )
    assert "--force" not in worktree_remove.args


def test_remove_system_retains_record_when_registration_probe_fails(
    tmp_path,
):
    record, tracking_dir = _record(tmp_path)
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.sessions.kill_tmux_session"), \
         patch("agent_worktrees.git_ops.remove_worktree", return_value=False), \
         patch(
             "agent_worktrees.git_ops.list_worktree_paths",
             side_effect=RuntimeError("registration probe failed"),
         ), \
         patch("agent_worktrees.output._json_output"):
        result = cli.cmd_remove_system(args)

    assert result == 1
    assert Path(record.worktree_path).exists()
    assert (tracking_dir / "managed-1.yaml").exists()


def test_remove_system_retains_missing_path_when_still_registered(
    tmp_path,
):
    record, tracking_dir = _record(tmp_path)
    Path(record.worktree_path).rmdir()
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.sessions.kill_tmux_session"), \
         patch("agent_worktrees.git_ops.remove_worktree", return_value=False), \
         patch(
             "agent_worktrees.git_ops.list_worktree_paths",
             return_value=[record.worktree_path],
         ), \
         patch("agent_worktrees.output._json_output"):
        result = cli.cmd_remove_system(args)

    assert result == 1
    assert (tracking_dir / "managed-1.yaml").exists()


def test_remove_system_retains_record_when_yaml_unlink_fails(
    tmp_path,
):
    record, tracking_dir = _record(tmp_path)
    record.worktree_path = ""
    record.branch = ""

    yaml_path = tracking_dir / "managed-1.yaml"
    original_unlink = Path.unlink
    attempted = []

    def unlink(path, *args, **kwargs):
        if path == yaml_path:
            attempted.append(path)
            raise PermissionError("locked")
        return original_unlink(path, *args, **kwargs)

    with patch("pathlib.Path.unlink", unlink):
        removed, warnings = cli._remove_managed_worktree(
            record,
            _config(tmp_path).default_repo,
            tracking_dir,
            force=True,
        )

    assert removed is False
    assert attempted == [yaml_path]
    assert warnings == ["launch-seed remove failed: locked"]
    assert yaml_path.exists()


def test_worktree_registration_probe_can_fail_closed(tmp_path):
    failure = types.SimpleNamespace(
        returncode=128,
        stdout="",
        stderr="fatal: not a git repository",
    )

    with patch("agent_worktrees.git_ops.git", return_value=failure), \
         pytest.raises(RuntimeError, match="not a git repository"):
        git_ops.list_worktree_paths(cwd=tmp_path, fail_on_error=True)


def _init_dirty_git_worktree(worktree: Path) -> None:
    """Turn a plain directory into a minimal real git repo with one
    uncommitted change, so ``git_ops.classify_worktree`` reports DIRTY."""
    import subprocess

    def _git(*args):
        subprocess.run(
            ["git", *args], cwd=worktree, check=True,
            capture_output=True, text=True,
        )

    _git("init", "--quiet")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test")
    (worktree / "committed.txt").write_text("v1", encoding="utf-8")
    _git("add", "committed.txt")
    _git("commit", "--quiet", "-m", "initial")
    (worktree / "uncommitted.txt").write_text("scratch", encoding="utf-8")


def test_remove_system_refuses_dirty_worktree_by_default(tmp_path):
    record, tracking_dir = _record(tmp_path)
    _init_dirty_git_worktree(Path(record.worktree_path))
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    message = json_error.call_args.args[0]
    assert "uncommitted change" in message
    # Nothing was torn down: the record and the working tree survive.
    assert (tracking_dir / "managed-1.yaml").exists()
    assert (Path(record.worktree_path) / "uncommitted.txt").exists()


def test_remove_system_refuses_open_pr_by_default(tmp_path):
    record, tracking_dir = _record(tmp_path)
    record.prs = [tracking.PRRecord(state="open", url="https://example/pulls/9", number=9)]
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    message = json_error.call_args.args[0]
    assert "open PR" in message
    assert "https://example/pulls/9" in message
    assert (tracking_dir / "managed-1.yaml").exists()


def test_remove_system_refuses_live_resource_claim_by_default(tmp_path):
    record, tracking_dir = _record(tmp_path)
    record.resources = [
        tracking.ResourceClaim(kind="codespace", ref="example-cs-1", state="active")
    ]
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    message = json_error.call_args.args[0]
    assert "unsettled outbound resource claim" in message
    assert "codespace:example-cs-1" in message
    assert (tracking_dir / "managed-1.yaml").exists()


def test_remove_system_bridge_kind_blocker_mentions_owning_service(tmp_path):
    record, tracking_dir = _record(tmp_path)
    record.resources = [
        tracking.ResourceClaim(kind="codespace", ref="example-cs-1", state="active")
    ]
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        cli.cmd_remove_system(args)

    message = json_error.call_args.args[0]
    assert "agent-bridge" in message


def test_remove_system_force_bypasses_all_guards(tmp_path):
    record, tracking_dir = _record(tmp_path)
    _init_dirty_git_worktree(Path(record.worktree_path))
    record.prs = [tracking.PRRecord(state="open", url="https://example/pulls/9", number=9)]
    record.resources = [
        tracking.ResourceClaim(kind="codespace", ref="example-cs-1", state="active")
    ]
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=True)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.sessions.kill_tmux_session"), \
         patch("agent_worktrees.git_ops.list_worktree_paths"), \
         patch("agent_worktrees.git_ops.remove_worktree", return_value=True), \
         patch("agent_worktrees.git_ops.git") as git, \
         patch("agent_worktrees.disposition_history.remove"), \
         patch("agent_worktrees.activity.log_event"), \
         patch("agent_worktrees.output._json_output") as json_output:
        git.return_value.returncode = 0
        result = cli.cmd_remove_system(args)

    assert result == 0
    json_output.assert_called_once_with({"removed": "managed-1"})
    assert not (tracking_dir / "managed-1.yaml").exists()


def test_remove_system_help_does_not_advertise_force():
    """--force exists (tested above) but must not appear in --help output --
    a caller should hit the refusal message and resolve the blocking state,
    not discover this escape hatch by reading --help."""
    parser = cli.build_parser()
    remove_system_parser = None
    for action in parser._subparsers._group_actions:
        for choice_name, subparser in action.choices.items():
            if choice_name == "remove-system":
                remove_system_parser = subparser
    assert remove_system_parser is not None
    help_text = remove_system_parser.format_help()
    assert "--force" not in help_text


def test_remove_system_refuses_when_checkout_gone_but_branch_unpushed(tmp_path):
    """A missing checkout directory must not bypass the unpushed-commit
    check -- the branch ref (and any commits on it) lives in the shared
    anchor repo regardless of whether the working directory still exists."""
    record, tracking_dir = _record(tmp_path)
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    import subprocess

    def _git(*args, cwd=anchor):
        subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        )

    _git("init", "--quiet", "-b", "master")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test")
    (anchor / "f.txt").write_text("base", encoding="utf-8")
    _git("add", "f.txt")
    _git("commit", "--quiet", "-m", "base")
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=anchor, check=True,
        capture_output=True, text=True,
    ).stdout.strip()
    # Simulate having fetched origin/master at `base_sha` -- no real remote
    # needed, just the remote-tracking ref classify/rev-list reads.
    _git("update-ref", "refs/remotes/origin/master", base_sha)
    _git("checkout", "--quiet", "-b", record.branch)
    (anchor / "f.txt").write_text("unpushed change", encoding="utf-8")
    _git("commit", "--quiet", "-am", "unpushed work")
    _git("checkout", "--quiet", "master")
    # Simulate the checkout directory being gone entirely (e.g. /tmp cleared).
    import shutil

    shutil.rmtree(record.worktree_path)
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    config = types.SimpleNamespace(
        default_repo=types.SimpleNamespace(
            anchor=str(anchor), remote="origin", default_branch="master",
            worktree_root=str(tmp_path / "worktree_root"),
        ),
        repos={},
        repo_name="demo",
    )

    with patch("agent_worktrees.config.load_config", return_value=config), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    message = json_error.call_args.args[0]
    assert "not merged into" in message
    assert "checkout directory is missing" in message
    assert (tracking_dir / "managed-1.yaml").exists()


def test_remove_system_treats_unknown_classification_as_blocker(tmp_path):
    """A classify_worktree timeout reports UNKNOWN with dirty=0 -- must not
    be read as 'clean' and fall through to forced removal."""
    record, tracking_dir = _record(tmp_path)
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    unknown_info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNKNOWN)
    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.git_ops.classify_worktree", return_value=unknown_info), \
         patch("agent_worktrees.git_ops.is_branch_merged", return_value=True), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    message = json_error.call_args.args[0]
    assert "could not safely classify" in message
    assert (tracking_dir / "managed-1.yaml").exists()


def test_remove_system_refuses_creating_pr_by_default(tmp_path):
    """`creating` is as live as `open` -- an in-flight PR is still an
    obligation even before it has finished opening."""
    record, tracking_dir = _record(tmp_path)
    record.prs = [tracking.PRRecord(state="creating")]
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    assert "in-progress or open PR" in json_error.call_args.args[0]


def test_remove_system_allows_squash_merged_branch(tmp_path):
    """A worktree branch whose content was squash-merged upstream keeps its
    original (pre-squash) commits locally -- those must not read as
    'unpushed' forever after. `is_branch_merged` (tree/patch-id aware, not
    raw SHA ancestry) is the correct check."""
    record, tracking_dir = _record(tmp_path)
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    clean_info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED, current_branch=record.branch)
    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.sessions.kill_tmux_session"), \
         patch("agent_worktrees.git_ops.classify_worktree", return_value=clean_info), \
         patch("agent_worktrees.git_ops.is_branch_merged", return_value=True), \
         patch("agent_worktrees.git_ops.list_worktree_paths"), \
         patch("agent_worktrees.git_ops.remove_worktree", return_value=True), \
         patch("agent_worktrees.git_ops.git") as git, \
         patch("agent_worktrees.disposition_history.remove"), \
         patch("agent_worktrees.activity.log_event"), \
         patch("agent_worktrees.output._json_output") as json_output:
        git.return_value.returncode = 0
        git.return_value.stdout = "0"
        result = cli.cmd_remove_system(args)

    assert result == 0
    json_output.assert_called_once_with({"removed": "managed-1"})


def test_remove_system_rechecks_immediately_before_removal(tmp_path):
    """The initial check and the removal are not one atomic step -- a claim
    that appears in between (a concurrent writer) must still block removal,
    not just the very first check."""
    record, tracking_dir = _record(tmp_path)
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    clean_calls = {"n": 0}

    def _blockers(rec, repo):
        clean_calls["n"] += 1
        if clean_calls["n"] == 1:
            return []  # initial check: looked clean
        return ["unsettled outbound resource claim(s): codespace:late-claim"]

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.managed_worktree_guard.blockers_for", side_effect=_blockers), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    assert clean_calls["n"] == 2
    message = json_error.call_args.args[0]
    assert "appeared after the initial check" in message
    assert "late-claim" in message
    assert (tracking_dir / "managed-1.yaml").exists()


def test_remove_system_force_skips_the_immediate_recheck(tmp_path):
    """--force means the caller already accepted the risk -- it must skip
    both the initial check AND the immediate pre-removal recheck."""
    record, tracking_dir = _record(tmp_path)
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=True)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.sessions.kill_tmux_session"), \
         patch("agent_worktrees.git_ops.list_worktree_paths"), \
         patch("agent_worktrees.git_ops.remove_worktree", return_value=True), \
         patch("agent_worktrees.git_ops.git") as git, \
         patch("agent_worktrees.disposition_history.remove"), \
         patch("agent_worktrees.activity.log_event"), \
         patch("agent_worktrees.managed_worktree_guard.blockers_for") as blockers, \
         patch("agent_worktrees.output._json_output") as json_output:
        git.return_value.returncode = 0
        git.return_value.stdout = "0"
        result = cli.cmd_remove_system(args)

    assert result == 0
    blockers.assert_not_called()
    json_output.assert_called_once_with({"removed": "managed-1"})


def test_remove_system_refuses_checkout_branch_drift(tmp_path):
    """The checkout was switched to a different branch than tracked -- must
    not silently discard whatever that drifted branch carries."""
    record, tracking_dir = _record(tmp_path)
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    drifted_info = git_ops.WorktreeStateInfo(
        state=git_ops.WorktreeState.COMPLETED,
        current_branch="some-other-branch",
        branch_drift=True,
    )
    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.git_ops.classify_worktree", return_value=drifted_info), \
         patch("agent_worktrees.git_ops.is_branch_merged", return_value=True), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    message = json_error.call_args.args[0]
    assert "some-other-branch" in message
    assert "reconcile the drift" in message


def test_remove_system_refuses_empty_state_pr_record(tmp_path):
    """A PR record whose state hasn't been populated yet ("") is still a
    live/non-terminal PR per has_live_pr() -- not yet-open is not the same
    as never-going-to-open."""
    record, tracking_dir = _record(tmp_path)
    record.prs = [tracking.PRRecord(state="")]
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    assert "in-progress or open PR" in json_error.call_args.args[0]


def test_remove_system_resolves_record_repo_not_default(tmp_path):
    """A managed worktree belonging to a different configured repo than the
    invoking context's default must be checked/removed against ITS OWN repo,
    not against config.default_repo."""
    record, tracking_dir = _record(tmp_path)
    record.repo = "other-repo"
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=True)

    default_anchor = tmp_path / "default-anchor"
    default_anchor.mkdir()
    other_anchor = tmp_path / "other-anchor"
    other_anchor.mkdir()
    other_repo = cli.cfg.RepoConfig(
        anchor=str(other_anchor), remote="origin", default_branch="master",
        worktree_root=str(tmp_path / "other-worktree-root"),
    )
    config = cli.cfg.Config(
        srcroot=str(tmp_path), machine="machine", platform="windows", repo_name="demo",
        repos={"demo": cli.cfg.RepoConfig(
            anchor=str(default_anchor), remote="origin", default_branch="master",
            worktree_root=str(tmp_path / "default-worktree-root"),
        ), "other-repo": other_repo},
    )

    with patch("agent_worktrees.config.load_config", return_value=config), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.sessions.kill_tmux_session"), \
         patch("agent_worktrees.git_ops.list_worktree_paths"), \
         patch("agent_worktrees.git_ops.remove_worktree", return_value=True) as remove_worktree, \
         patch("agent_worktrees.git_ops.git") as git, \
         patch("agent_worktrees.disposition_history.remove"), \
         patch("agent_worktrees.activity.log_event"), \
         patch("agent_worktrees.output._json_output") as json_output:
        git.return_value.returncode = 0
        git.return_value.stdout = "0"
        result = cli.cmd_remove_system(args)

    assert result == 0
    json_output.assert_called_once_with({"removed": "managed-1"})
    # The removal ran against the record's OWN repo anchor, not the default.
    remove_worktree.assert_called_once_with(str(other_anchor), record.worktree_path)


def test_remove_system_refuses_gone_zombie_checkout(tmp_path):
    """A checkout directory that exists but has no .git entry (a zombie from
    a partial/aborted creation) must not silently pass -- it can still hold
    real, uninspected files."""
    record, tracking_dir = _record(tmp_path)
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    (Path(record.worktree_path) / "leftover.txt").write_text("orphaned content", encoding="utf-8")
    gone_info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.GONE)
    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.git_ops.classify_worktree", return_value=gone_info), \
         patch("agent_worktrees.git_ops.is_branch_merged", return_value=True), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    message = json_error.call_args.args[0]
    assert "could not safely classify" in message
    assert "gone" in message
    assert (Path(record.worktree_path) / "leftover.txt").exists()


def test_remove_system_refuses_orphan_checkout(tmp_path):
    """No merge-base could be established (unrelated history) -- ahead/
    behind can't be trusted, so this must not pass unclassified."""
    record, tracking_dir = _record(tmp_path)
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    orphan_info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.ORPHAN)
    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.git_ops.classify_worktree", return_value=orphan_info), \
         patch("agent_worktrees.git_ops.is_branch_merged", return_value=True), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    message = json_error.call_args.args[0]
    assert "could not safely classify" in message
    assert "orphan" in message


def test_remove_system_refuses_when_inbound_owner_claimant_alive(tmp_path):
    """A worktree that is ITSELF another worktree's outbound resource
    (rec.owner_ref) must not be discarded while its owner still expects it
    -- matching prune.assess()'s claimed-resource-not-reclaimed rule, which
    remove-system previously had no equivalent for at all."""
    record, tracking_dir = _record(tmp_path)
    record.owner_ref = "machine-a/some-project/some-worktree-id"
    record.status = "active"
    clean_info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED, current_branch=record.branch)
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.git_ops.classify_worktree", return_value=clean_info), \
         patch("agent_worktrees.git_ops.is_branch_merged", return_value=False), \
         patch("agent_worktrees.claimant.resolve_claimant_alive", return_value=True), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    message = json_error.call_args.args[0]
    assert "owned as a resource by machine-a/some-project/some-worktree-id" in message
    assert "claimant alive" in message


def test_remove_system_refuses_when_inbound_owner_claimant_unconfirmed(tmp_path):
    """An unconfirmed (None) claimant liveness is spared, not assumed gone --
    same direction prune.assess() fails toward."""
    record, tracking_dir = _record(tmp_path)
    record.owner_ref = "machine-a/some-project/some-worktree-id"
    record.status = "active"
    clean_info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED, current_branch=record.branch)
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.git_ops.classify_worktree", return_value=clean_info), \
         patch("agent_worktrees.git_ops.is_branch_merged", return_value=False), \
         patch("agent_worktrees.claimant.resolve_claimant_alive", return_value=None), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    assert "claimant liveness unconfirmed" in json_error.call_args.args[0]


def test_remove_system_allows_inbound_owner_claimant_confirmed_gone(tmp_path):
    """A claimant confirmed gone (probe returns False) frees the OWNER-CLAIM
    blocker specifically, same as prune.assess() -- even though the branch
    isn't merged (so this worktree is still blocked overall for that
    unrelated, independent reason)."""
    record, tracking_dir = _record(tmp_path)
    record.status = "active"
    record.owner_ref = "machine-a/some-project/some-worktree-id"
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    clean_info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED, current_branch=record.branch)
    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.claimant.resolve_claimant_alive", return_value=False), \
         patch("agent_worktrees.git_ops.classify_worktree", return_value=clean_info), \
         patch("agent_worktrees.git_ops.is_branch_merged", return_value=False), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    message = json_error.call_args.args[0]
    assert "owned as a resource by" not in message
    assert "not merged into" in message


def test_remove_system_allows_finalized_resource_despite_owner_ref(tmp_path):
    """A finalized resource is collectable garbage even under a live
    claimant -- prune.assess()'s owner_moved_on narrowing -- so
    remove-system must not probe claimant liveness at all here."""
    record, tracking_dir = _record(tmp_path)
    record.owner_ref = "machine-a/some-project/some-worktree-id"
    record.status = "finalized"
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    clean_info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED, current_branch=record.branch)
    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.sessions.kill_tmux_session"), \
         patch("agent_worktrees.claimant.resolve_claimant_alive") as resolve_alive, \
         patch("agent_worktrees.git_ops.classify_worktree", return_value=clean_info), \
         patch("agent_worktrees.git_ops.is_branch_merged", return_value=True), \
         patch("agent_worktrees.git_ops.list_worktree_paths"), \
         patch("agent_worktrees.git_ops.remove_worktree", return_value=True), \
         patch("agent_worktrees.git_ops.git") as git, \
         patch("agent_worktrees.disposition_history.remove"), \
         patch("agent_worktrees.activity.log_event"), \
         patch("agent_worktrees.output._json_output") as json_output:
        git.return_value.returncode = 0
        git.return_value.stdout = "0"
        result = cli.cmd_remove_system(args)

    assert result == 0
    resolve_alive.assert_not_called()
    json_output.assert_called_once_with({"removed": "managed-1"})


def test_remove_system_refuses_detached_head_checkout(tmp_path):
    """A detached HEAD reports current_branch=None, which is falsy --
    branch_drift alone never catches it, so an unmerged commit sitting under
    no branch name could otherwise reach forced removal unchecked."""
    record, tracking_dir = _record(tmp_path)
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    detached_info = git_ops.WorktreeStateInfo(
        state=git_ops.WorktreeState.COMPLETED, current_branch=None, branch_drift=False,
    )
    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.git_ops.classify_worktree", return_value=detached_info), \
         patch("agent_worktrees.git_ops.is_branch_merged", return_value=True), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    assert "detached" in json_error.call_args.args[0]


def test_remove_system_fails_closed_on_unknown_record_repo(tmp_path):
    """A record whose repo name is non-empty but not a registered repo must
    not silently fall back to config.default_repo -- that could check/
    remove against a completely different repo's anchor (e.g. after a repo
    entry is renamed/removed)."""
    record, tracking_dir = _record(tmp_path)
    record.repo = "some-unregistered-repo"
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=True)

    config = _config(tmp_path)
    config = replace(config, repos={})
    with patch("agent_worktrees.config.load_config", return_value=config), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    message = json_error.call_args.args[0]
    assert "could not resolve a configured repository" in message
    assert "some-unregistered-repo" in message
    assert (tracking_dir / "managed-1.yaml").exists()


def test_remove_system_refuses_empty_scaffold_owner_claim_despite_trivial_merge(tmp_path):
    """is_branch_merged is trivially true for a branch with zero commits
    beyond upstream (a just-created, still-empty scaffold) -- that must NOT
    count as 'owner moved on'. prune._content_verdict deliberately keeps the
    claimant guard for its `empty` category since the parent may still be
    about to populate it."""
    record, tracking_dir = _record(tmp_path)
    record.owner_ref = "machine-a/some-project/some-worktree-id"
    record.status = "active"
    tracking.save_record(record, tracking_dir / "managed-1.yaml")
    args = argparse.Namespace(worktree_id=record.worktree_id, json=True, force=False)

    empty_info = git_ops.WorktreeStateInfo(
        state=git_ops.WorktreeState.UNUSED, current_branch=record.branch,
    )
    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.git_ops.classify_worktree", return_value=empty_info), \
         patch("agent_worktrees.git_ops.is_branch_merged", return_value=True), \
         patch("agent_worktrees.claimant.resolve_claimant_alive", return_value=True), \
         patch("agent_worktrees.output._json_error") as json_error:
        json_error.return_value = 1
        result = cli.cmd_remove_system(args)

    assert result == 1
    message = json_error.call_args.args[0]
    assert "owned as a resource by machine-a/some-project/some-worktree-id" in message


def _empty_system_record(tmp_path: Path) -> tuple[str, Path]:
    tracking_dir = tmp_path / "tracking"
    tracking_dir.mkdir()
    wt_id = "sys-config-reflect-20261203-172744-e6d4"
    (tracking_dir / f"{wt_id}.yaml").write_bytes(b"")
    return wt_id, tracking_dir


def test_remove_system_removes_empty_system_record_without_checkout(tmp_path):
    wt_id, tracking_dir = _empty_system_record(tmp_path)
    args = argparse.Namespace(worktree_id=wt_id, json=True)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.git_ops.list_worktree_paths", return_value=[]), \
         patch("agent_worktrees.activity.log_event"), \
         patch("agent_worktrees.output._json_output") as json_output:
        result = cli.cmd_remove_system(args)

    assert result == 0
    assert json_output.call_args.args[0]["empty_record"] is True
    assert not (tracking_dir / f"{wt_id}.yaml").exists()


def test_remove_system_retains_empty_record_while_checkout_remains(tmp_path):
    wt_id, tracking_dir = _empty_system_record(tmp_path)
    config = _config(tmp_path)
    checkout = Path(config.repos["demo"].worktree_root) / wt_id
    args = argparse.Namespace(worktree_id=wt_id, json=True)

    with patch("agent_worktrees.config.load_config", return_value=config), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch(
             "agent_worktrees.git_ops.list_worktree_paths", return_value=[checkout],
         ) as probe, \
         patch("agent_worktrees.output._json_error", return_value=1) as json_error:
        result = cli.cmd_remove_system(args)

    assert result == 1
    message = json_error.call_args.args[0]
    assert str(checkout) in message
    assert "remove --force" not in message
    assert probe.call_args.kwargs["isolated_repository"] is True
    assert (tracking_dir / f"{wt_id}.yaml").exists()


def test_remove_system_refuses_empty_non_system_record(tmp_path):
    tracking_dir = tmp_path / "tracking"
    tracking_dir.mkdir()
    (tracking_dir / "managed-1.yaml").write_bytes(b"")
    args = argparse.Namespace(worktree_id="managed-1", json=True)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch("agent_worktrees.output._json_error", return_value=1):
        result = cli.cmd_remove_system(args)

    assert result == 1
    assert (tracking_dir / "managed-1.yaml").exists()


def test_remove_system_retains_empty_record_when_checkout_probe_fails(tmp_path):
    wt_id, tracking_dir = _empty_system_record(tmp_path)
    args = argparse.Namespace(worktree_id=wt_id, json=True)

    with patch("agent_worktrees.config.load_config", return_value=_config(tmp_path)), \
         patch("agent_worktrees.config.tracking_dir", return_value=tracking_dir), \
         patch(
             "agent_worktrees.git_ops.list_worktree_paths",
             side_effect=git_ops.GitError(["git"], 128, "not a git repository"),
         ), \
         patch("agent_worktrees.output._json_error", return_value=1):
        result = cli.cmd_remove_system(args)

    assert result == 1
    assert (tracking_dir / f"{wt_id}.yaml").exists()
