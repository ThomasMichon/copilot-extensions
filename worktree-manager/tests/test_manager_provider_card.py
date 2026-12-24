"""Manager reconciles its versionless registration after selector publication."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from worktree_manager import self_install as install
from worktree_manager import daemon_health, doctor_cli, source_config
from worktree_manager.model import Coverage


@pytest.fixture
def application(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    repo = Path(__file__).resolve().parents[2]
    root = tmp_path / "manager"
    slot = root / "versions" / "2.0.0"
    (slot / "references").mkdir(parents=True)
    (slot / "application.json").write_text("{}", encoding="utf-8")
    shutil.copyfile(
        repo / "libs" / "installer-engine" / "runtime_application_binstubs.py",
        slot / "runtime_application_binstubs.py",
    )
    shutil.copyfile(
        repo / "worktree-manager" / "references" / "control-plane-provider.json",
        slot / "references" / "control-plane-provider.json",
    )
    bin_dir = tmp_path / "bin"
    registry = tmp_path / "providers"
    registry.mkdir()
    monkeypatch.setattr(install, "local_bin", lambda: bin_dir)
    monkeypatch.setattr(install, "control_plane_providers_dir", lambda: registry)
    return slot, bin_dir, registry / "worktree-manager.json"


@pytest.mark.parametrize("failure", (None, "permission", "foreign", "busy"))
def test_registration_is_reconciled_only_after_marker_publication(
    application: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, failure: str | None,
) -> None:
    slot, bin_dir, card = application
    root = slot.parent.parent
    old_card = (b'{"provider":"another-provider"}' if failure == "foreign"
                else b'{"obsolete":"unverified discovery metadata"}')
    card.write_bytes(old_card)
    installer = install._runtime_installer()
    publication = installer.runtime._runtime_component("versioned_runtime_publication")
    state_path = publication.state_path
    target_leases = publication.target_leases
    replace = install._replace_with_retry
    frontdoors_held = False

    def prove_frontdoor(path: Path, **options: Any) -> Any:
        assert path != card
        return state_path(path, **options)

    def lease_frontdoors(base: Path, targets: list[Path]) -> Any:
        @contextmanager
        def held() -> Iterator[None]:
            nonlocal frontdoors_held
            with target_leases(base, targets):
                frontdoors_held = True
                try:
                    yield
                finally:
                    frontdoors_held = False

        if card in targets:
            assert targets == [card]
            assert frontdoors_held and install.current_version(root) == slot.name
            return target_leases(base, targets)
        return held()

    def activate(base: Path, version: str, **options: Any) -> None:
        options["before_publish"]()
        assert card.read_bytes() == old_card
        install._write_marker(base, version)

    def publish(source: Path, target: Path) -> None:
        if target == card:
            assert install.current_version(root) == slot.name
            assert frontdoors_held and (root / ".manager-frontdoors.json").is_file()
            if failure == "permission":
                raise PermissionError("fixture cannot update provider registration")
        replace(source, target)

    monkeypatch.setattr(publication, "state_path", prove_frontdoor)
    monkeypatch.setattr(publication, "target_leases", lease_frontdoors)
    monkeypatch.setattr(installer, "activate", activate)
    monkeypatch.setattr(install, "_replace_with_retry", publish)
    if failure == "busy":
        def busy_card(target: Path, _root: Path, _publication: Any) -> None:
            assert target == card and install.current_version(root) == slot.name
            raise TimeoutError("fixture advisory lease is busy")

        monkeypatch.setattr(install, "advisory_card_lease", busy_card)
    result = install._complete_slot(slot, slot, "2.0.0", root, previous=None, was_current=False, reused=False)
    assert result.action == "installed"
    if failure:
        assert "could not refresh the provider registration" in caplog.text
        assert card.read_bytes() == old_card
        return

    expected_bin = str(bin_dir / install._primary_binstub_name())
    if os.name == "nt":
        from agent_procutil import _daemon_instance_owner as owner

        assert owner._path_owner_sid(card) == owner._current_sids(os.getpid())[0]
    assert json.loads(card.read_text(encoding="utf-8")) == {
        "schema_version": 1,
        "provider": "worktree-manager",
        "description": "copilot-extensions Worktree Manager",
        "minimum_version": "0.1.0-dev21",
        "command": [expected_bin],
        "provider_root": str(root),
        "resident_picker": {
            "version": 1, "command": [expected_bin, "--resident-picker"],
            "session": {"version": 1, "root": str(root)},
        },
    }
    initial_id = card.stat().st_ino
    install._write_control_plane_provider_manifest(slot, root=root)
    assert card.stat().st_ino == initial_id


def test_doctor_warns_about_stale_card_without_changing_core_readiness(
    application: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    slot, _, card = application
    root = slot.parent.parent
    card.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(doctor_cli, "detect_baseline", lambda: [])
    monkeypatch.setattr(doctor_cli, "mis_registered_repos", lambda: [])
    monkeypatch.setattr(doctor_cli, "coverage", lambda: Coverage("local"))
    monkeypatch.setattr(daemon_health, "doctor_report", lambda **_: {})
    monkeypatch.setattr(doctor_cli, "core_status", lambda: SimpleNamespace(
        state="installed", runtime_dir="", runtime_present=True, venv_present=True,
        binstub=None, installed=True,
    ))
    monkeypatch.setattr(doctor_cli, "self_status", lambda: install.SelfInstallStatus(slot.name, None, str(root)))
    monkeypatch.setattr(source_config, "resolved_repo", lambda: "example")
    monkeypatch.setattr(source_config, "resolved_ref", lambda: "dev")
    assert doctor_cli.cmd_doctor(["--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["core"]["installed"] is True
    assert "registration is stale or unavailable" in report["self"]["provider_registration_warning"]
    assert card.read_text(encoding="utf-8") == "{}"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_refresh_preserves_an_alternate_provider_at_the_canonical_name(
    application: tuple[Path, Path, Path], caplog: pytest.LogCaptureFixture, encoding: str,
) -> None:
    slot, _, card = application
    body = '{"schema_version":1,"provider":"alternate","command":["alternate"],"minimum_version":"1.0.0"}'.encode(encoding)
    card.write_bytes(body)
    install._reconcile_control_plane_provider_manifest(slot, slot.parent.parent)
    assert card.read_bytes() == body
    assert "registration belongs to another provider" in caplog.text


@pytest.mark.parametrize("corruption", ("boolean", "nested"))
def test_registration_regenerates_malformed_card(
    application: tuple[Path, Path, Path], corruption: str,
) -> None:
    slot, _, card = application
    root = slot.parent.parent
    expected = install._expected_control_plane_provider_manifest(slot, root=root)
    if corruption == "boolean":
        card.write_text(json.dumps({**expected, "schema_version": True}), encoding="utf-8")
    else:
        card.write_text("[" * 1500 + "0" + "]" * 1500, encoding="utf-8")
    assert install._control_plane_provider_manifest_is_stale(slot, root=root)
    install._write_control_plane_provider_manifest(slot, root=root)
    assert json.loads(card.read_text(encoding="utf-8")) == expected


def test_registration_does_not_follow_an_indirect_registry(
    application: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    slot, _, card = application
    real_lstat = type(card).lstat

    def indirect(path: Path) -> os.stat_result:
        if path == card.parent:
            import stat

            return os.stat_result((stat.S_IFLNK, 0, 0, 0, 0, 0, 0, 0, 0, 0))
        return real_lstat(path)

    monkeypatch.setattr(type(card), "lstat", indirect)
    install._reconcile_control_plane_provider_manifest(slot, slot.parent.parent)
    assert not card.exists()
    assert "registry parent is indirect" in caplog.text


def test_refresh_preserves_an_indirect_card_destination(
    application: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import stat

    slot, _, card = application
    original = b'{"provider":"alternate"}'
    card.write_bytes(original)
    real_lstat = Path.lstat

    def indirect(path: Path) -> os.stat_result:
        if path == card:
            return os.stat_result((stat.S_IFLNK, 0, 0, 0, 0, 0, 0, 0, 0, 0))
        return real_lstat(path)

    monkeypatch.setattr(Path, "lstat", indirect)
    install._reconcile_control_plane_provider_manifest(slot, slot.parent.parent)
    assert card.read_bytes() == original
    assert "registration is indirect or not a regular file" in caplog.text
