"""Enrollment observes the actual installed receiver before publishing consent."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest

from worktree_manager import agent_plugin_runtime, self_install
from worktree_manager import automatic_updates_legacy as legacy
from worktree_manager.automatic_updates_policy import PolicyError

_RECEIVER = """
import argparse, json, sys
payload = json.loads(sys.argv.pop(1))
parser = argparse.ArgumentParser(allow_abbrev=False)
parser.add_argument("--project", required=True)
commands = parser.add_subparsers(dest="command", required=True)
update = commands.add_parser("update", allow_abbrev=False)
update.add_argument("--inventory", action="store_true")
update.add_argument("--json", action="store_true")
args = parser.parse_args()
assert args.project == "example" and args.inventory and args.json
print(json.dumps(payload))
"""


def inventory(root: Path) -> dict[str, Any]:
    return {
        "contract": 1,
        "execution_source": str(root),
        "automatic_update_capabilities": [
            "queued-automatic-ownership/v1",
            "borrowed-engine-automatic-ownership/v1",
        ],
        "additive_future_field": {"ignored": True},
    }


def installed_receiver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any],
    *, program: str = _RECEIVER,
) -> tuple[list[str], Path]:
    root = tmp_path / "engine"
    command = [sys.executable, "-c", program, json.dumps(payload)]
    selected = (command, root)
    monkeypatch.setattr(self_install, "default_root", lambda: tmp_path / "manager")
    monkeypatch.setattr(
        agent_plugin_runtime, "resolve_installed_plugin_invocation",
        lambda plugin, **kwargs: selected if plugin == "agent-worktrees" else None,
    )
    return selected


def test_current_installed_receiver_is_observed_through_real_parser_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed_receiver(tmp_path, monkeypatch, inventory(tmp_path / "engine"))
    legacy.require_engine_admission("example")
    assert not (tmp_path / "manager").exists()


@pytest.mark.parametrize("change", [
    {"automatic_update_capabilities": []},
    {"automatic_update_capabilities": ["queued-automatic-ownership/v1"]},
    {"contract": True},
    {"execution_source": "relative/engine"},
])
def test_prior_or_incompatible_receiver_cannot_supply_enrollment_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any],
) -> None:
    installed_receiver(
        tmp_path, monkeypatch, {**inventory(tmp_path / "engine"), **change},
    )
    with pytest.raises(PolicyError, match="canonical installer before Manager enrollment"):
        legacy.require_engine_admission("example")
    assert not (tmp_path / "manager").exists()


def test_inventory_from_another_installation_is_not_selected_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed_receiver(tmp_path, monkeypatch, inventory(tmp_path / "other-engine"))
    with pytest.raises(PolicyError, match="selected installed Engine lacks"):
        legacy.require_engine_admission("example")


def test_prior_parser_refusal_is_not_replayed_as_an_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    program = _RECEIVER.replace('update.add_argument("--inventory", action="store_true")', "")
    installed_receiver(tmp_path, monkeypatch, inventory(tmp_path / "engine"), program=program)
    with pytest.raises(PolicyError, match="unrecognized arguments: --inventory"):
        legacy.require_engine_admission("example")
    assert not (tmp_path / "manager").exists()


def test_selected_receiver_change_requires_fresh_enrollment_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = installed_receiver(tmp_path, monkeypatch, inventory(tmp_path / "engine"))
    selections = iter((selected, ([sys.executable, "-m", "other_engine"], selected[1])))
    monkeypatch.setattr(
        agent_plugin_runtime, "resolve_installed_plugin_invocation",
        lambda *args, **kwargs: next(selections),
    )
    with pytest.raises(PolicyError, match="changed during"):
        legacy.require_engine_admission("example")


def test_absent_receiver_names_unsupported_automatic_enrollment_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed_receiver(tmp_path, monkeypatch, {})
    monkeypatch.setattr(
        agent_plugin_runtime, "resolve_installed_plugin_invocation",
        lambda *args, **kwargs: None,
    )
    with pytest.raises(PolicyError, match="automatic Manager enrollment requires"):
        legacy.require_engine_admission("example")
    assert not (tmp_path / "manager").exists()
