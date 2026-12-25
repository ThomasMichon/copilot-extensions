"""Actor-effective PR-flow wiring for networked command surfaces."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import output, pr_ops, providers, tracking
from agent_worktrees import pr_state_cli, worktree_identity


def _config() -> cfg.Config:
    repo = cfg.RepoConfig(
        anchor="/anchor",
        worktree_root="/worktrees",
        default_branch="main",
        pr=cfg.PRConfig(
            enabled=True,
            required=True,
            provider="github",
            roles={
                "maintain": cfg.PRRoleOverride(
                    merge_actor="submitter-direct",
                ),
            },
        ),
    )
    return cfg.Config(
        srcroot="/src",
        machine="host",
        platform="linux",
        repo_name="repo",
        repos={"repo": repo},
    )


def _args(*, no_live: bool) -> argparse.Namespace:
    return argparse.Namespace(
        config=None,
        worktree_id="wt",
        all=False,
        no_live=no_live,
        threads=False,
        resolve_threads=False,
        json=True,
    )


def _patch_status_shell(
    monkeypatch: pytest.MonkeyPatch, config: cfg.Config, captured: dict[str, Any],
) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda path=None: config)
    monkeypatch.setattr(cfg, "tracking_dir", lambda: Path("/tracking"))
    monkeypatch.setattr(
        worktree_identity, "_infer_worktree_id", lambda value, config: value
    )
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
    monkeypatch.setattr(output, "_json_output", lambda value: captured.update(value))
    monkeypatch.setattr(
        tracking,
        "load_record",
        lambda path: tracking.WorktreeRecord(
            worktree_id="wt", repo="repo", machine="host", platform="linux",
            branch="worktree/wt", worktree_path="/worktrees/wt",
            started_at="", last_resumed_at="", resume_count=0,
            title=None, status="active", completed_at=None,
            prs=[tracking.PRRecord(repo="o/r", state="open", number=1)],
        ),
    )


def test_pr_status_reports_effective_actor_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()
    captured: dict[str, Any] = {}
    status_args: dict[str, Any] = {}
    _patch_status_shell(monkeypatch, config, captured)
    monkeypatch.setattr(providers, "get_provider", lambda name: object())
    monkeypatch.setattr(
        providers,
        "account_token_for_slug",
        lambda slug, prcfg: "tok",
    )
    monkeypatch.setattr(
        providers,
        "actor_viewer_permission",
        lambda *args, **kwargs: "maintain",
    )

    def fake_status(worktree_id: str, **kwargs: Any) -> dict[str, Any]:
        status_args.update(kwargs)
        return {"worktree_id": worktree_id, "has_pr": False, "pr_count": 0}

    monkeypatch.setattr(pr_ops, "pr_status", fake_status)

    rc = pr_state_cli.cmd_pr_status(_args(no_live=False))

    assert rc == 0
    assert captured["flow"]["profile"] == "pr-self-merge"
    assert captured["flow"]["configured_profile"] == "pr-human-merge"
    assert captured["flow"]["resolution"] == "actor-role"
    assert captured["flow"]["viewer_permission"] == "maintain"
    assert status_args["prcfg"].merge_actor == "submitter-direct"


def test_pr_status_no_live_stays_configured_and_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()
    captured: dict[str, Any] = {}
    _patch_status_shell(monkeypatch, config, captured)
    monkeypatch.setattr(
        providers,
        "get_provider",
        lambda name: (_ for _ in ()).throw(
            AssertionError("offline status must not resolve provider permission")
        ),
    )
    monkeypatch.setattr(
        pr_ops,
        "pr_status",
        lambda worktree_id, **kwargs: {
            "worktree_id": worktree_id,
            "has_pr": False,
            "pr_count": 0,
        },
    )

    rc = pr_state_cli.cmd_pr_status(_args(no_live=True))

    assert rc == 0
    assert captured["flow"]["profile"] == "pr-human-merge"
    assert captured["flow"]["configured_profile"] == "pr-human-merge"
    assert captured["flow"]["resolution"] == "configured"
    assert captured["flow"]["viewer_permission"] == ""


@pytest.mark.parametrize(
    "verdict,expected",
    [
        ("APPROVED", "approved"),
        ("approved", "approved"),
        ("CHANGES_REQUESTED", "changes-requested"),
        ("REQUEST_CHANGES", "changes-requested"),
        ("COMMENTED", "commented"),
    ],
)
def test_status_reminder_preserves_observed_review_state(
    monkeypatch: pytest.MonkeyPatch, verdict: str, expected: str,
) -> None:
    config = _config()
    captured: dict[str, Any] = {}
    _patch_status_shell(monkeypatch, config, captured)
    monkeypatch.setattr(
        pr_ops, "pr_status", lambda *args, **kwargs: {
            "has_pr": True,
            "state": "open",
            "live": {"verdict": verdict},
        },
    )

    assert pr_state_cli.cmd_pr_status(_args(no_live=True)) == 0
    assert captured["reminder"]["state"] == expected
