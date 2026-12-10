"""Application-footprint path arithmetic and owner-cell equivalence."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SOURCE))
from configuration_context.footprint import (  # noqa: E402
    application_root,
    registry_root,
    retained_runtime_sdk,
    same_installation_cell,
    same_owner,
    worktrees_runtime_root,
)


def _slot(home: Path, application: str) -> Path:
    environment = home / ".copilot-extensions/apps" / application / "versions/1.0.0/.venv"
    environment.mkdir(parents=True)
    return environment


def test_application_root_follows_the_running_slot(tmp_path: Path) -> None:
    environment = _slot(tmp_path, "agent-mcp")
    module = environment / "Lib/site-packages/agent_mcp/configuration.py"
    module.parent.mkdir(parents=True)
    module.write_text("")
    root = application_root("agent-mcp", prefix=environment, origin=module)
    assert root == tmp_path / ".copilot-extensions/apps/agent-mcp"
    assert worktrees_runtime_root(root) == tmp_path / ".copilot-extensions/apps/agent-worktrees"
    assert registry_root(root) == tmp_path / ".copilot-extensions/registry"


def test_application_root_rejects_other_layouts_and_borrowed_sources(tmp_path: Path) -> None:
    environment = _slot(tmp_path, "agent-mcp")
    assert application_root("agent-vault", prefix=environment) is None
    assert application_root("agent-mcp", prefix=tmp_path / ".agent-mcp/venv") is None
    checkout = tmp_path / "src/agent_mcp/configuration.py"
    assert application_root("agent-mcp", prefix=environment, origin=checkout) is None


def test_retained_runtime_sdk_requires_the_slot_resolver(tmp_path: Path) -> None:
    environment = _slot(tmp_path, "agent-mcp")
    assert retained_runtime_sdk(environment) is None
    resolver = environment.parent / ".runtime-bootstrap/versioned_runtime.py"
    resolver.parent.mkdir()
    resolver.write_text("")
    assert retained_runtime_sdk(environment) == resolver


@pytest.mark.parametrize("linked", [False, True])
def test_retained_runtime_sdk_reads_a_legacy_root_venv_in_place(tmp_path: Path, linked: bool) -> None:
    root = tmp_path / ".agent-index"
    target = root / "versions/1.0.0"
    resolver = target / ".runtime-bootstrap/versioned_runtime.py"
    resolver.parent.mkdir(parents=True)
    resolver.write_text("")
    decoy = root / ".runtime-bootstrap/versioned_runtime.py"
    decoy.parent.mkdir()
    decoy.write_text("")
    environment = root / ".venv"
    expected = environment / ".runtime-bootstrap/versioned_runtime.py"
    if linked:
        try:
            environment.symlink_to(Path("versions/1.0.0"), target_is_directory=True)
        except OSError:
            pytest.skip("symlinks are unavailable")
    else:
        expected.parent.mkdir(parents=True)
        expected.write_text("")
    assert retained_runtime_sdk(environment) == expected


def test_relocated_registry_is_the_same_native_cell(tmp_path: Path) -> None:
    legacy = tmp_path / ".agent-worktrees"
    relocated = tmp_path / ".copilot-extensions/registry"
    assert same_installation_cell(legacy, relocated)
    assert same_installation_cell(relocated, legacy)
    assert not same_installation_cell(tmp_path / "other/registry", legacy)
    assert not same_installation_cell(relocated, tmp_path / "elsewhere/.agent-worktrees")


def test_same_owner_matches_a_legacy_delivered_context(tmp_path: Path) -> None:
    fresh = {"repository_id": "r", "installation_cell": str(tmp_path / ".copilot-extensions/registry")}
    delivered = {"repository_id": "r", "installation_cell": str(tmp_path / ".agent-worktrees")}
    assert same_owner(fresh, delivered)
    assert not same_owner(fresh, {**delivered, "repository_id": "other"})
