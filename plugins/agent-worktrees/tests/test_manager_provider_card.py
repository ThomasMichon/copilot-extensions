"""A Manager registration cannot select a pinned or older runtime."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import control_plane_providers as providers


def _card(home: Path) -> dict[str, Any]:
    binstub = str(home / ".local" / "bin" / "worktree-manager")
    return {
        "schema_version": 1, "provider": "worktree-manager", "command": [binstub],
        "minimum_version": "0.1.0-dev21", "provider_root": str(home / "manager"),
        "resident_picker": {
            "version": 1, "command": [binstub, "--resident-picker"],
            "session": {"version": 1, "root": str(home / "manager")},
        },
    }


@pytest.mark.parametrize("field", ("root", "command", "resident-root"))
def test_manager_card_rejects_version_slot_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str,
) -> None:
    payload = _card(tmp_path)
    monkeypatch.setattr(providers, "_registered_manager_root", lambda: tmp_path / "manager")
    pinned = tmp_path / "manager" / "versions" / "0.1.0-dev3"
    if field == "root":
        payload["provider_root"] = str(pinned)
    elif field == "command":
        command = str(pinned / "bin" / "worktree-manager")
        payload["command"] = [command]
        payload["resident_picker"]["command"] = [command, "--resident-picker"]
    else:
        payload["resident_picker"]["session"]["root"] = str(pinned)
    with pytest.raises(ValueError, match="version slot"):
        providers._parse_control_plane_provider_manifest(payload, source_path=str(tmp_path / "card.json"))


def test_manager_card_does_not_lower_the_version_floor(tmp_path: Path) -> None:
    payload = _card(tmp_path)
    payload["minimum_version"] = "0.0.0"
    manifest = providers._parse_control_plane_provider_manifest(
        payload, source_path=str(tmp_path / "card.json"),
    )
    assert manifest.minimum_version_text == "0.1.0-dev21"


def test_manager_card_allows_a_versions_named_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "versions" / "profile"
    monkeypatch.setattr(providers, "_registered_manager_root", lambda: home / "manager")
    payload = _card(home)
    manifest = providers._parse_control_plane_provider_manifest(
        payload, source_path=str(tmp_path / "card.json"),
    )
    assert manifest.provider_root == payload["provider_root"]
