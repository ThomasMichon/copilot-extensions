"""Recovery must not borrow a credential command from the working tree."""

from pathlib import Path

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests import protocol_gitea, repo_config
from agent_pull_requests.protocol_base import ResolvedToken
from test_attribution_recovery import _ARGS, _FORGE, _REPO, Forge, forge as forge


@pytest.mark.parametrize("has_committed", [False, True])
def test_recovery_excludes_working_tree_config_before_resolving_token(
    forge: Forge, monkeypatch: pytest.MonkeyPatch, has_committed: bool,
) -> None:
    config = Path.cwd() / repo_config._INREPO_CANDIDATES[0]
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        f"pr:\n  provider: gitea\n  api_base: {_FORGE}\n  token_command: fixture-checkout-command\n",
        encoding="utf-8",
    )
    if not has_committed:
        ordinary = repo_config.resolve_repo_config(_REPO, cwd=Path.cwd(), verb="update")
        assert ordinary.source == "project"
        assert ordinary.token_command == "fixture-checkout-command"
    else:
        monkeypatch.setattr(
            repo_config, "_load_committed_inrepo_config",
            lambda *a, **k: ({
                "pr": {"provider": "gitea", "api_base": _FORGE, "token_command": "fixture-committed-command"},
            }, "inrepo-committed"),
        )

    commands: list[str] = []

    def resolve(config: repo_config.ResolvedRepoConfig) -> ResolvedToken:
        commands.append(config.token_command)
        return ResolvedToken("synthetic-fixture")

    monkeypatch.setattr(protocol_gitea, "resolve_driver_token", resolve)
    assert cli.main([*_ARGS, "--opening-event", str(forge.event_path)]) == 0
    assert commands == ["fixture-committed-command" if has_committed else ""]
    assert not forge.writes
