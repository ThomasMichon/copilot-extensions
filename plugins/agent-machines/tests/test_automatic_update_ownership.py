"""The additive ownership contract observes policy without enrolling an updater."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from zdd.cutover_lock import CutoverLockedError

from agent_machines import automatic_update_ownership as ownership


@pytest.fixture(autouse=True)
def isolated_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))


def write_policy(tmp_path: Path, owner: str = "manager", **overrides: Any) -> Path:
    payload = {
        "schema": "copilot-extensions.automatic-updates",
        "version": 1,
        "owner": owner,
        "provenance": "explicit-user",
        "user_disabled": False,
        "interval_seconds": 3600,
        "project": "example" if owner == "manager" else None,
        "external_controller": "example-controller" if owner == "external" else None,
        **overrides,
    }
    path = tmp_path / "manager" / "automatic-updates.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_automatic_ownership_absent_is_standalone(tmp_path: Path) -> None:
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == "standalone"
    assert not result.blocks_legacy_schedule
    assert not result.hands_off_suite
    assert result.refusal(automatic=True) is None
    assert not result.path.parent.exists()


@pytest.mark.parametrize("owner", ["manager", "external", "disabled"])
def test_automatic_ownership_valid_contract(tmp_path: Path, owner: str) -> None:
    path = write_policy(tmp_path, owner)
    before = path.read_bytes()
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == owner
    assert result.blocks_legacy_schedule
    assert result.hands_off_suite
    assert path.read_bytes() == before
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("owner", ["manager", "external", "disabled"])
def test_automatic_ownership_nullable_project_requires_non_manager(
    tmp_path: Path,
    owner: str,
) -> None:
    write_policy(tmp_path, owner, project=None)
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == ("refused" if owner == "manager" else owner)
    if owner == "manager":
        assert "requires a nonempty project" in result.detail


@pytest.mark.parametrize(
    "override",
    [
        {"unexpected": True},
        {"version": True},
        {"version": 2},
        {"schema": "other"},
        {"owner": []},
        {"owner": "unknown"},
        {"provenance": " "},
        {"provenance": "line\nbreak"},
        {"user_disabled": 1},
        {"user_disabled": True},
        {"interval_seconds": True},
        {"interval_seconds": 299},
        {"interval_seconds": 86401},
        {"interval_seconds": 300.0},
        {"project": ""},
        {"project": []},
        {"external_controller": "conflict"},
    ],
)
def test_automatic_ownership_invalid_contract_refused(
    tmp_path: Path,
    override: dict[str, Any],
) -> None:
    write_policy(tmp_path, **override)
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == "refused"
    assert result.blocks_legacy_schedule
    assert not result.hands_off_suite
    assert result.refusal() == result.detail


def test_automatic_ownership_external_requires_controller(tmp_path: Path) -> None:
    write_policy(tmp_path, "external", external_controller=None)
    assert ownership.read_update_ownership(tmp_path).state == "refused"


@pytest.mark.parametrize(
    "text",
    ["{", "[]", "null", '{"owner":"manager","owner":"external"}'],
)
def test_automatic_ownership_invalid_json_refused(tmp_path: Path, text: str) -> None:
    path = write_policy(tmp_path)
    path.write_text(text, encoding="utf-8")
    assert ownership.read_update_ownership(tmp_path).state == "refused"


def test_automatic_ownership_duplicate_in_complete_policy_refused(tmp_path: Path) -> None:
    path = write_policy(tmp_path)
    text = path.read_text(encoding="utf-8")
    path.write_text(text[:-1] + ', "owner": "external"}', encoding="utf-8")
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == "refused"
    assert "duplicate policy field: owner" in result.detail


def test_automatic_ownership_directory_is_not_absent(tmp_path: Path) -> None:
    path = tmp_path / "manager" / "automatic-updates.json"
    path.mkdir(parents=True)
    assert ownership.read_update_ownership(tmp_path).state == "refused"


def test_automatic_ownership_invalid_encoding_is_not_absent(tmp_path: Path) -> None:
    path = write_policy(tmp_path)
    path.write_bytes(b"\xff")
    assert ownership.read_update_ownership(tmp_path).state == "refused"


@pytest.mark.parametrize("linked_part", ["policy", "root", "ancestor"])
def test_automatic_ownership_dangling_is_not_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    linked_part: str,
) -> None:
    root = tmp_path / "manager"
    if linked_part == "policy":
        root.mkdir()
        link = root / "automatic-updates.json"
    elif linked_part == "root":
        link = root
    else:
        link = tmp_path / "linked-parent"
        monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(link / "manager"))
    _symlink(link, tmp_path / "missing", directory=linked_part != "policy")
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == "refused"
    assert result.blocks_legacy_schedule


def _symlink(link: Path, target: Path, *, directory: bool) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        pytest.skip(f"symbolic links are unavailable: {exc}")


@pytest.mark.parametrize("linked_part", ["root", "ancestor"])
@pytest.mark.parametrize("policy_present", [False, True])
def test_automatic_ownership_valid_linked_root_preserves_absence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    linked_part: str,
    policy_present: bool,
) -> None:
    target = tmp_path / "real"
    target.mkdir()
    link = tmp_path / "linked"
    _symlink(link, target, directory=True)
    root = link if linked_part == "root" else link / "manager"
    if policy_present:
        path = write_policy(tmp_path)
        destination = target / "automatic-updates.json"
        if linked_part == "ancestor":
            destination = target / "manager" / "automatic-updates.json"
            destination.parent.mkdir()
        destination.write_bytes(path.read_bytes())
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == ("manager" if policy_present else "standalone")


@pytest.mark.parametrize("owner", ["manager", "external"])
def test_automatic_ownership_declared_owner_refuses_suite_update(
    tmp_path: Path, owner: str,
) -> None:
    write_policy(tmp_path, owner)
    result = ownership.read_update_ownership(tmp_path)
    for automatic in (False, True):
        refusal = result.refusal(automatic=automatic)
        assert refusal is not None and owner in refusal


def test_automatic_ownership_user_disable_only_refuses_automatic(tmp_path: Path) -> None:
    write_policy(tmp_path, "disabled", user_disabled=True)
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == "disabled"
    assert result.refusal() is None
    refusal = result.refusal(automatic=True)
    assert refusal is not None and "explicitly disabled" in refusal


@pytest.mark.parametrize("interval", [300, 86400])
def test_automatic_ownership_interval_boundaries(tmp_path: Path, interval: int) -> None:
    write_policy(tmp_path, interval_seconds=interval)
    assert ownership.read_update_ownership(tmp_path).state == "manager"


def test_automatic_ownership_home_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT")
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    assert ownership.ownership_policy_path() == (
        tmp_path / "profile" / ".worktree-manager" / "automatic-updates.json"
    )
    assert ownership.ownership_policy_path(tmp_path) == (
        tmp_path / ".worktree-manager" / "automatic-updates.json"
    )
    monkeypatch.delenv("USERPROFILE")
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    assert ownership.ownership_policy_path() == (
        tmp_path / "home" / ".worktree-manager" / "automatic-updates.json"
    )


@pytest.mark.parametrize("supplied_home", ["~", "~/nested"])
def test_automatic_ownership_expands_supplied_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    supplied_home: str,
) -> None:
    profile = tmp_path / "profile"
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT")
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    base = profile / "nested" if supplied_home.endswith("nested") else profile
    assert ownership.ownership_policy_path(Path(supplied_home)) == (
        base / ".worktree-manager" / "automatic-updates.json"
    )


def test_automatic_ownership_transaction_is_inert_until_acquired(tmp_path: Path) -> None:
    guard = ownership.suite_update_transaction(tmp_path)
    assert not guard.held
    assert not (tmp_path / "manager").exists()


def test_automatic_ownership_transaction_serializes_same_root(tmp_path: Path) -> None:
    first = ownership.suite_update_transaction(tmp_path)
    second = ownership.suite_update_transaction(tmp_path)
    with first:
        with pytest.raises(CutoverLockedError):
            second.acquire()
    with second:
        assert second.held


def test_automatic_ownership_transaction_roots_are_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = ownership.suite_update_transaction(tmp_path)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "other-manager"))
    second = ownership.suite_update_transaction(tmp_path)
    with first, second:
        assert first.held and second.held


def test_automatic_ownership_staging_new_footprint_preserves_legacy_veto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    selector = tmp_path / ".copilot-extensions" / "install-footprint"
    selector.parent.mkdir(parents=True)
    selector.write_text("new\n", encoding="utf-8")

    # Legacy Manager policy exists, but new app Manager slot is not yet complete.
    legacy_policy = tmp_path / ".worktree-manager" / "automatic-updates.json"
    legacy_policy.parent.mkdir(parents=True)
    legacy_policy.write_text(
        json.dumps({
            "schema": "copilot-extensions.automatic-updates",
            "version": 1,
            "owner": "disabled",
            "provenance": "test",
            "user_disabled": True,
            "interval_seconds": 3600,
            "project": None,
            "external_controller": None,
        }),
        encoding="utf-8",
    )

    during_staging = ownership.read_update_ownership(tmp_path)
    assert during_staging.state == "disabled"
    assert during_staging.path == legacy_policy

    # Once the new app Manager slot is completed, absent app policy means standalone.
    app_root = tmp_path / ".copilot-extensions" / "apps" / "worktree-manager"
    slot = app_root / "versions" / "1.0.0"
    py_rel = Path(".venv") / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    (slot / py_rel).parent.mkdir(parents=True)
    (slot / py_rel).write_bytes(b"")
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": "1.0.0", "completed_at": "2026-12-19T00:00:00Z", "pid": 42}),
        encoding="utf-8",
    )
    (app_root / "current-version").write_text("1.0.0\n", encoding="utf-8")

    after_ready = ownership.read_update_ownership(tmp_path)
    assert after_ready.state == "standalone"
    assert after_ready.path == app_root / "automatic-updates.json"
