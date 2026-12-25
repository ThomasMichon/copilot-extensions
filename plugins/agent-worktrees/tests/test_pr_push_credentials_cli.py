"""Typed source-push credentials do not authorize labels or foreign providers."""
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path

import pytest

from agent_worktrees import __main__ as cli, config as cfg, pr_config, pr_source_publication
from test_pr_author_cli import author as author, out as out


def test_source_push_advertises_selected_observation_support(author: cfg.Config, out: StringIO) -> None:
    assert cli.main(["pr-author-capabilities", "--repo", "project/repo", "--json"]) == 0
    assert json.loads(out.getvalue())["operations"]["source-push-observe-credentials"] is True


@pytest.mark.parametrize("origin", [False, True])
def test_typed_push_cannot_use_unavailable_provider_or_observe_credentials_for_labels(
    author: cfg.Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, out: StringIO, origin: bool,
) -> None:
    if not origin:
        repo = replace(author.default_repo, pr=replace(author.default_repo.pr, provider="github"))
        monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug",
                            lambda *_: pr_config.ForeignRepoResolution(repo, "project/repo"))
    monkeypatch.setattr(pr_source_publication, "publish_source", lambda *a, **k: pytest.fail("push"))
    argv = [
        "pr-push", "--repo", "project/repo", "--workspace", str(tmp_path), "--branch", "topic",
        "--expected-head", "a" * 40, "--credential-command", "[]", "--json",
    ]
    if origin:
        argv += ["--publication-origin", "test", "--publication-label", "source:test"]
    assert cli.main(argv) == 1
    error = json.loads(out.getvalue())["error"]
    assert "cannot reconcile publication labels" in error if origin else "requires an enabled Azure DevOps" in error
