"""A Manager registration cannot select a pinned or older runtime."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import control_plane_providers as providers, manager_recovery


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


@pytest.mark.skipif(os.name != "nt", reason="native extended Windows spelling")
def test_manager_card_uses_canonical_frontdoor_for_equivalent_windows_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("USERPROFILE", str(home))
    expected = home / ".local" / "bin" / "worktree-manager.cmd"
    expected.parent.mkdir(parents=True)
    expected.write_text("versionless fixture", encoding="utf-8")
    card = _card(home)
    equivalent = "\\\\?\\" + str(expected)
    card["command"] = [equivalent]
    card["resident_picker"]["command"] = [equivalent, "--resident-picker"]
    parsed = providers._parse_control_plane_provider_manifest(card, source_path=str(tmp_path / "card.json"))
    bound = providers._bind_manager_application_card(parsed)
    assert bound.command == (str(expected),)
    assert bound.resident_picker_command == (str(expected), "--resident-picker")


@pytest.mark.parametrize("stale", ("malformed", "older-slot"))
def test_update_adoption_uses_owned_manager_inputs_instead_of_stale_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale: str,
) -> None:
    home = tmp_path / "home"
    root = home / "selected-manager"
    slot = root / "versions" / "2.0.0"
    registry = home / "providers"
    local_bin = home / ".local" / "bin"
    slot.mkdir(parents=True)
    registry.mkdir()
    local_bin.mkdir(parents=True)
    (root / "current-version").write_text(slot.name, encoding="utf-8")
    (slot / "pyproject.toml").write_text(
        '[project]\nname = "copilot-extensions-worktree-manager"\n', encoding="utf-8",
    )
    primary = local_bin / ("worktree-manager.cmd" if os.name == "nt" else "worktree-manager")
    primary.write_text("fixture qualified by the selected Manager package", encoding="utf-8")
    card = registry / "worktree-manager.json"
    if stale == "malformed":
        card.write_text("{stale card", encoding="utf-8")
    else:
        monkeypatch.setattr(providers, "_manager_application_root", lambda: root)
        old = _card(home)
        old["provider_root"] = str(root / "versions" / "1.0.0")
        card.write_text(json.dumps(old), encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    monkeypatch.setenv(providers._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(registry))
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)

    selection = manager_recovery.controller_selection()
    assert selection.adoption is not None
    assert selection.adoption.root == root
    assert selection.adoption.command == (str(primary),)
    assert card not in dict(selection.adoption.evidence)
    card.write_text("{concurrent metadata repair", encoding="utf-8")
    selection.verify()
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "alternate-manager")
    with pytest.raises(manager_recovery.RecoveryRefused, match="Selected control-plane provider"):
        manager_recovery.controller_selection()
