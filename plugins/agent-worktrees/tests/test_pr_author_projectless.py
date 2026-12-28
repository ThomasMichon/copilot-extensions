"""Target-only author discovery does not need or provide claimant custody."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_worktrees import __main__ as cli, config, repos
from agent_worktrees.invocation_project import resolve_invocation_project
from agent_worktrees.project_routing import _is_no_project_invocation

_TARGET = "owner/widget"
_REMOTE = "https://forge.example/owner/widget.git"
_ARGS = ["pr-author-capabilities", f"--repo={_TARGET}", "--json"]


def test_projectless_capabilities_load_only_the_exact_registered_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "_ACTIVE_PROJECT", None)
    monkeypatch.setattr(cli, "_resolve_active_project", lambda _explicit: (None, None))
    policy = config.RepoConfig(
        anchor=str(tmp_path), worktree_root=str(tmp_path / "worktrees"),
        pr=config.PRConfig(enabled=True, provider="gitea", repository=_TARGET),
    )
    loaded: list[str] = []

    def registered(*, strict: bool) -> list[repos.RepoEntry]:
        assert strict
        return [
            repos.RepoEntry(name="unrelated", remote="https://forge.example/owner/other.git"),
            repos.RepoEntry(name="local-widget", remote=_REMOTE),
        ]

    def load(name: str) -> config.Config:
        loaded.append(name)
        return config.Config(
            srcroot=str(tmp_path), machine="test", platform="linux", repo_name=name,
            repos={"local-widget": policy},
        )

    monkeypatch.setattr(repos, "list_repos", registered)
    monkeypatch.setattr(config, "load_project_config", load)
    assert cli.main(_ARGS) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["repo"] == _TARGET and payload["provider"] == "gitea"
    assert payload["operations"]["qualified-create"] is True
    assert payload["operations"]["thread-resolve"] is False
    assert loaded == ["local-widget"] and config.active_project() is None
    assert not _is_no_project_invocation(["pr-update", f"--repo={_TARGET}", "--json"])


@pytest.mark.parametrize("count,detail", [
    (0, "needs a registered PR target"),
    (2, "Ambiguous registered PR target"),
])
def test_projectless_capabilities_refuse_missing_or_ambiguous_bindings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str],
    count: int, detail: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "_ACTIVE_PROJECT", None)
    monkeypatch.setattr(cli, "_resolve_active_project", lambda _explicit: (None, None))
    monkeypatch.setattr(repos, "list_repos", lambda *, strict: [
        repos.RepoEntry(name=f"widget-{i}", remote=_REMOTE) for i in range(count)
    ])
    monkeypatch.setattr(config, "load_project_config", lambda _name: pytest.fail("ambiguous policy loaded"))
    assert cli.main(_ARGS) == 1
    payload = json.loads(capfd.readouterr().out)
    assert payload["repo"] == _TARGET and detail in payload["error"]
    assert "operations" not in payload


def test_explicit_unavailable_project_cannot_fall_back_to_target_only_discovery() -> None:
    with pytest.raises(ValueError, match="Explicit project is unavailable"):
        resolve_invocation_project(
            _ARGS, "unavailable", lambda _: (None, None), lambda _: False, _is_no_project_invocation,
        )
