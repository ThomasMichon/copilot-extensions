"""User settings encoding at the update marketplace discovery boundary."""

import json
from pathlib import Path

import pytest

from agent_worktrees import update_auth_sources as sources

pytestmark = pytest.mark.guard


@pytest.mark.parametrize(
    ("base_encoding", "local_encoding"),
    [("utf-8-sig", "utf-8"), ("utf-8", "utf-8-sig")],
)
def test_bom_in_either_user_settings_layer_preserves_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base_encoding: str, local_encoding: str,
) -> None:
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "enabledPlugins": {"tool@private": True, "tool@base": True},
                "extraKnownMarketplaces": {
                    "private": {"source": {"source": "github", "repo": "team/old"}},
                    "base": {"source": {"source": "github", "repo": "team/base"}},
                },
            }
        ),
        encoding=base_encoding,
    )
    (tmp_path / "settings.local.json").write_text(
        json.dumps(
            {
                "enabledPlugins": {"tool@private": False},
                "extraKnownMarketplaces": {
                    "private": {"source": {"source": "github", "repo": "team/current"}}
                },
            }
        ),
        encoding=local_encoding,
    )
    selected = {item.id: (item.repo, item.required) for item in sources.marketplaces(None)}
    assert selected == {
        "marketplace:base": ("base", True),
        "marketplace:private": ("current", False),
    }


def test_bom_does_not_hide_invalid_user_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    (tmp_path / "settings.json").write_text("{invalid", encoding="utf-8-sig")

    with pytest.raises(json.JSONDecodeError, match="Expecting property name"):
        sources.marketplaces(None)
