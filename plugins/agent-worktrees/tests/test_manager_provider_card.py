"""A Manager registration cannot select a pinned or older runtime."""

from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import subprocess
from typing import Any

import pytest
from agent_procutil import no_window_kwargs

from agent_worktrees import control_plane_providers as providers, manager_launch_cli, manager_recovery, update_driver_cli
from agent_worktrees import manager_launcher_ownership
from test_manager_recovery import legacy_stub


def write_application_binstub(stub: Path, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = Path(__file__).resolve().parents[3] / "libs" / "installer-engine" / "runtime_application_binstubs.py"
    monkeypatch.setattr(manager_launcher_ownership, "_trusted_application_renderer", lambda: source)
    render = runpy.run_path(str(source))["global_binstubs"]
    body = render("worktree-manager", "WORKTREE_MANAGER_ROOT", ".worktree-manager", root=root)[stub.name]
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_bytes(body.encode("utf-8"))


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


def test_regenerated_card_does_not_override_an_earlier_legacy_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(providers, "_application_layout_selected", lambda: False)
    monkeypatch.setattr(providers, "_registered_manager_root", lambda: tmp_path / "manager")
    canonical = _card(tmp_path)
    registered = {**canonical, "minimum_version": "2.0.0", "command": [str(tmp_path / "legacy-wrapper")]}
    registered.pop("resident_picker")
    alias = tmp_path / "registered-manager.json"
    alias.write_text(json.dumps(registered), encoding="utf-8")
    (tmp_path / "worktree-manager.json").write_text(json.dumps(canonical), encoding="utf-8")
    chosen = providers._discover_control_plane_provider_manifests(directory=tmp_path)["worktree-manager"]
    assert chosen.source_path == str(alias)
    assert chosen.command == tuple(registered["command"]) and chosen.minimum_version_text == "2.0.0"


def test_stale_generated_legacy_card_uses_the_layout_or_explicit_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "layout"
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(providers, "_application_layout_selected", lambda: False)
    monkeypatch.setattr(providers, "_manager_layout_root", lambda: root)
    monkeypatch.setenv(providers._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(tmp_path))
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)
    card = _card(tmp_path)
    stub = providers._application_binstub_path()
    _, body = legacy_stub()
    stub.parent.mkdir(parents=True)
    stub.write_bytes(body.encode("utf-8"))
    command = str(stub)
    card["command"] = [command]
    card["resident_picker"]["command"] = [command, "--resident-picker"]
    (tmp_path / "worktree-manager.json").write_text(json.dumps(card), encoding="utf-8")
    for selected in (root, tmp_path / "explicit"):
        if selected != root:
            monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(selected))
        chosen = dict(update_driver_cli._request_context(controller=True, cwd=tmp_path))
        assert Path(chosen["WORKTREE_MANAGER_ROOT"]) == selected
        recovery, effective = manager_recovery._registration(tmp_path)
        assert recovery is not None and Path(recovery.provider_root) == selected and not effective


def test_indirect_canonical_card_does_not_advertise_an_alternate_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = tmp_path / "providers"
    registry.mkdir()
    card = registry / "worktree-manager.json"
    card.write_text(json.dumps({**_card(tmp_path), "provider": "alternate"}), encoding="utf-8")
    is_symlink = Path.is_symlink
    read = Path.read_bytes
    monkeypatch.setattr(Path, "is_symlink", lambda path: path == card or is_symlink(path))

    def unread(path: Path) -> bytes:
        if path == card:
            pytest.fail("indirect canonical card must not be read")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", unread)
    assert providers._discover_control_plane_provider_manifests(directory=registry) == {}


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


@pytest.mark.parametrize("launch_validation", [False, True])
def test_manager_card_does_not_lower_the_version_floor(tmp_path: Path, launch_validation: bool) -> None:
    payload = _card(tmp_path)
    payload["minimum_version"] = "0.0.0"
    manifest = providers._parse_control_plane_provider_manifest(
        payload, source_path=str(tmp_path / "card.json"), launch_validation=launch_validation,
    )
    assert manifest.minimum_version_text == "0.1.0-dev21"


def test_manager_card_rejects_a_link_into_a_version_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "manager"
    command = root / "versions" / "1.0.0" / "worktree-manager"
    command.parent.mkdir(parents=True)
    command.touch()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(command)
    except OSError as error:
        pytest.skip(f"symlink creation unavailable: {error}")
    monkeypatch.setattr(providers, "_registered_manager_root", lambda: root)
    card = _card(tmp_path)
    card["command"] = [str(alias)]
    card.pop("resident_picker")
    with pytest.raises(ValueError, match="version slot"):
        providers._parse_control_plane_provider_manifest(card, source_path=str(tmp_path / "card.json"))


def test_custom_legacy_manager_root_cannot_advertise_a_slot_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = tmp_path / "default-manager"
    monkeypatch.setattr(providers, "_registered_manager_root", lambda: selected)
    card = _card(tmp_path / "custom-installation")
    card["command"] = [str(Path(card["provider_root"]) / "versions" / "1.0.0" / "worktree-manager")]
    card.pop("resident_picker")
    with pytest.raises(ValueError, match="version slot"):
        providers._parse_control_plane_provider_manifest(card, source_path=str(tmp_path / "manager.json"))


@pytest.mark.parametrize("resident", [False, True])
@pytest.mark.parametrize("operand", ["absolute", "relative-cwd", "relative-root"])
@pytest.mark.parametrize("joined", [False, True])
def test_manager_command_rejects_a_fixed_operand_in_a_version_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resident: bool, operand: str, joined: bool,
) -> None:
    root = tmp_path / "manager"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(providers, "_registered_manager_root", lambda: root)
    card = _card(root)
    prefix = card["resident_picker"]["command"] if resident else card["command"]
    fixed_option = "--fixed-option="
    if not joined:
        prefix.append("--fixed-option")
    prefix.append((fixed_option if joined else "") + str(tmp_path / "ordinary-settings"))
    source_path = str(tmp_path / "manager.json")
    providers._parse_control_plane_provider_manifest(card, source_path=source_path)
    slot_path = root / "versions" / "1.0.0" / "manager-script"
    if operand == "relative-root":
        slot_path = Path("redirect") / ".." / slot_path.relative_to(root)
    elif operand == "relative-cwd":
        slot_path = slot_path.relative_to(tmp_path)
    prefix[-1] = (fixed_option if joined else "") + str(slot_path)
    with pytest.raises(ValueError, match="version slot"):
        providers._parse_control_plane_provider_manifest(card, source_path=source_path)


@pytest.mark.parametrize("layout", ["application", "retained"])
def test_manager_slot_cannot_disguise_itself_as_another_installation_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str,
) -> None:
    monkeypatch.setattr(providers, "_registered_manager_root", lambda: tmp_path / "default-manager")
    slot = tmp_path / "other-installation" / "versions" / "1.0.0"
    payload = slot / "payload" if layout == "retained" else slot
    payload.mkdir(parents=True)
    name = "copilot-extensions-worktree-manager"
    if layout == "application":
        name = f"uv-application-{name}"
    (payload / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n', encoding="utf-8")
    card = _card(tmp_path)
    card["provider_root"] = str(slot)
    card["command"] = [str(slot / "bin" / "worktree-manager")]
    card.pop("resident_picker")
    with pytest.raises(ValueError, match="version slot"):
        providers._parse_control_plane_provider_manifest(card, source_path=str(tmp_path / "manager.json"))


def test_relative_slot_pin_stays_in_provider_selection_as_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(providers, "_application_layout_selected", lambda: False)
    monkeypatch.setattr(providers, "_registered_manager_root", lambda: tmp_path / "manager")
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)
    card = _card(tmp_path)
    card["command"] = [str(Path("manager") / "versions" / "1.0.0" / "worktree-manager")]
    card.pop("resident_picker")
    (tmp_path / "worktree-manager.json").write_text(json.dumps(card), encoding="utf-8")
    (tmp_path / "alternate.json").write_text(json.dumps({
        **card, "provider": "alternate", "command": ["alternate"],
    }), encoding="utf-8")
    chosen, reason = manager_launch_cli._control_plane_provider_selection(directory=tmp_path)
    assert chosen is None and "Multiple control-plane providers" in reason
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "worktree-manager")
    chosen, reason = manager_launch_cli._control_plane_provider_selection(directory=tmp_path)
    assert chosen is None and "unavailable" in reason


def test_legacy_recovery_refuses_a_slot_pin_under_an_alternate_card_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "manager"
    registry = tmp_path / "providers"
    registry.mkdir()
    card = _card(tmp_path)
    card["provider_root"] = str(root / "versions" / "1.0.0")
    (registry / "old-advertisement.json").write_text(json.dumps(card), encoding="utf-8")
    monkeypatch.setenv(providers._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(registry))
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    monkeypatch.setattr(providers, "_application_layout_selected", lambda: False)
    with pytest.raises(ValueError, match="Invalid control-plane registration"):
        update_driver_cli._request_context(controller=True, cwd=tmp_path)


def test_manager_card_allows_a_versions_named_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "versions" / "1.0.0"
    home.mkdir(parents=True)
    (home / "pyproject.toml").write_text('[project]\nname = "unrelated-profile"\n', encoding="utf-8")
    monkeypatch.setattr(providers, "_registered_manager_root", lambda: home / "manager")
    payload = _card(home)
    manifest = providers._parse_control_plane_provider_manifest(
        payload, source_path=str(tmp_path / "card.json"),
    )
    assert manifest.provider_root == payload["provider_root"]


def test_application_card_binding_uses_the_normal_runtime_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    expected = tmp_path / ".local" / "bin" / (
        "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    )
    card = _card(tmp_path)
    card["command"] = [str(expected)]
    card.pop("resident_picker")
    root = tmp_path / "current-manager"
    monkeypatch.setattr(providers, "_registered_manager_root", lambda: root)
    parsed = providers._parse_control_plane_provider_manifest(card, source_path=str(tmp_path / "card.json"))
    write_application_binstub(expected, tmp_path / "stale", monkeypatch)
    with pytest.raises(ValueError, match="does not match the selected installation"):
        providers._bind_manager_application_card(parsed)
    write_application_binstub(expected, root, monkeypatch)
    bound = providers._bind_manager_application_card(parsed)
    assert bound.layout_bound and Path(bound.provider_root) == tmp_path / "current-manager"


@pytest.mark.parametrize("inside_apps", [True, False])
def test_application_card_binding_launches_the_selected_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inside_apps: bool,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    apps = tmp_path / ".copilot-extensions" / "apps"
    default = apps / "worktree-manager"
    selected = (apps if inside_apps else tmp_path) / "worktree-manager-canary"
    monkeypatch.setattr(providers, "_manager_application_root", lambda: default)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(selected))
    stub = providers._application_binstub_path()
    card = _card(tmp_path)
    card["command"] = [str(stub)]
    card["resident_picker"]["command"] = [str(stub), "--resident-picker"]
    parsed = providers._parse_control_plane_provider_manifest(card, source_path=str(tmp_path / "card.json"))
    extension = ".cmd" if os.name == "nt" else ".sh"
    command = [os.environ["ComSpec"], "/d", "/c", str(stub)] if os.name == "nt" else ["/bin/sh", str(stub)]
    for root, version, label in ((default, "1.0.0", "default"), (selected, "2.0.0", "canary")):
        slot = root / "versions" / version
        slot.mkdir(parents=True)
        (root / "current-version").write_text(f"{version}\n", encoding="utf-8")
        entry = slot / f"worktree-manager{extension}"
        entry.write_text(f"@echo {label}\n" if os.name == "nt" else f"#!/bin/sh\nprintf '%s\\n' {label}\n",
                         encoding="utf-8")
        if os.name != "nt":
            entry.chmod(0o700)

    def launch() -> str:
        env = manager_launch_cli._launch_probe_env()
        manager_launch_cli._bind_application_command_environment([str(stub)], env)
        child: subprocess.CompletedProcess[str] = subprocess.run(
            command, env=env, check=True, capture_output=True, text=True, timeout=10, **no_window_kwargs(),
        )
        return child.stdout.strip()

    write_application_binstub(stub, default, monkeypatch)
    if inside_apps:
        assert launch() == "default"
        with pytest.raises(ValueError, match="does not match the selected installation"):
            providers._bind_manager_application_card(parsed)
        write_application_binstub(stub, selected, monkeypatch)
    bound = providers._bind_manager_application_card(parsed)
    assert Path(bound.provider_root) == selected and launch() == "canary"


def test_legacy_fixed_launcher_arguments_are_not_allowed_on_the_application_card(
    tmp_path: Path,
) -> None:
    card = _card(tmp_path)
    card["command"].append("--legacy-config")
    card["resident_picker"]["command"] = [*card["command"], "--resident-picker"]
    parsed = providers._parse_control_plane_provider_manifest(card, source_path=str(tmp_path / "card.json"))
    assert parsed.command == tuple(card["command"])
    assert parsed.resident_picker_command == tuple(card["resident_picker"]["command"])
    with pytest.raises(ValueError, match="application must use a versionless command"):
        providers._bind_manager_application_card(parsed)


@pytest.mark.parametrize("filename", ["worktree-manager.json", pytest.param(
    "worktree-Manager.json", marks=pytest.mark.skipif(os.name != "nt", reason="Windows card path spelling"),
)])
def test_legacy_worktrees_with_app_profile_requires_the_application_binstub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    monkeypatch.setattr(providers, "_manager_application_root", lambda: None)
    suite = tmp_path / ".copilot-extensions"
    suite.mkdir()
    selector = suite / "install-footprint"
    registry = tmp_path / "providers"
    registry.mkdir()
    card_path = registry / filename
    card = _card(tmp_path)
    card["command"] = [str(tmp_path / "legacy-wrapper"), "--legacy-config"]
    card.pop("resident_picker")
    card_path.write_text(json.dumps(card), encoding="utf-8")
    selector.write_text("legacy\n", encoding="utf-8")
    assert "worktree-manager" in providers._discover_control_plane_provider_manifests(directory=registry)
    selector.write_text("new\n", encoding="utf-8")
    unavailable = providers._discover_control_plane_provider_manifests(directory=registry)
    assert unavailable["worktree-manager"].binding_unavailable
    alternate = {**card, "provider": "alternate", "command": ["exists"]}
    (registry / "alternate.json").write_text(json.dumps(alternate), encoding="utf-8")
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)
    chosen, reason = manager_launch_cli._control_plane_provider_selection(directory=registry)
    assert chosen is None and "Multiple control-plane providers" in reason
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "worktree-manager")
    chosen, reason = manager_launch_cli._control_plane_provider_selection(directory=registry)
    assert chosen is None and "binstub is unavailable" in reason
    name = "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    expected = tmp_path / ".local" / "bin" / name
    card["command"] = [str(expected)]
    write_application_binstub(expected, suite / "apps" / "worktree-manager", monkeypatch)
    (registry / "a-stale-manager.json").write_text(
        json.dumps({**card, "command": [str(tmp_path / "invalid-wrapper")]}), encoding="utf-8",
    )
    (registry / "b-valid-manager.json").write_text(json.dumps(card), encoding="utf-8")
    card_path.write_text(json.dumps(card), encoding="utf-8")
    found = providers._discover_control_plane_provider_manifests(directory=registry)["worktree-manager"]
    assert found.layout_bound and Path(found.provider_root) == suite / "apps" / "worktree-manager"
    assert Path(found.source_path) == card_path
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "cell-receipt.json"))
    assert not providers._application_layout_selected()
    assert providers._registered_manager_root() == tmp_path / ".worktree-manager"


def test_application_handoff_normalizes_the_root_passed_to_the_binstub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(providers, "_manager_application_root", lambda: tmp_path / "selected")
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path) + "//.worktree-manager")
    environment = manager_launch_cli._launch_probe_env()
    manager_launch_cli._bind_application_command_environment(
        [str(providers._application_binstub_path())], environment,
    )
    assert environment["WORKTREE_MANAGER_ROOT"] == str(tmp_path / "selected")
    assert os.environ["WORKTREE_MANAGER_ROOT"].endswith("//.worktree-manager")


@pytest.mark.skipif(os.name != "nt", reason="native extended Windows spelling")
def test_manager_card_uses_canonical_frontdoor_for_equivalent_windows_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("USERPROFILE", str(home))
    expected = home / ".local" / "bin" / "worktree-manager.cmd"
    root = home / "selected"
    monkeypatch.setattr(providers, "_registered_manager_root", lambda: root)
    write_application_binstub(expected, root, monkeypatch)
    card = _card(home)
    equivalent = "\\\\?\\" + str(expected)
    card["command"] = [equivalent]
    card["resident_picker"]["command"] = [equivalent, "--resident-picker"]
    parsed = providers._parse_control_plane_provider_manifest(card, source_path=str(tmp_path / "card.json"))
    bound = providers._bind_manager_application_card(parsed)
    assert bound.command == (str(expected),)
    assert bound.resident_picker_command == (str(expected), "--resident-picker")


@pytest.mark.parametrize("stale", (
    "malformed", "nested", "older-slot", "missing", "missing-with-alternate",
    "unreadable", "indirect", "nonregular", "noncanonical",
))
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
    name, body = legacy_stub()
    primary = local_bin / name
    primary.write_bytes(body.encode("utf-8"))
    card = registry / "worktree-manager.json"
    if stale in ("malformed", "nested"):
        invalid = "{stale card" if stale == "malformed" else "[" * 5_000 + "0" + "]" * 5_000
        card.write_text(invalid, encoding="utf-8")
    else:
        monkeypatch.setattr(providers, "_manager_application_root", lambda: root)
        old = _card(home)
        old["provider_root"] = str(home / "old-manager")
        if stale == "older-slot":
            old["provider_root"] = str(root / "versions" / "1.0.0")
        if stale == "noncanonical":
            card = registry / "previous-advertisement.json"
        if stale == "nonregular":
            card.mkdir()
        elif stale not in ("missing", "missing-with-alternate"):
            card.write_text(json.dumps(old), encoding="utf-8")
        if stale in ("unreadable", "indirect", "nonregular"):
            read = Path.read_bytes
            is_symlink = Path.is_symlink

            def read_bytes(path: Path) -> bytes:
                if path == card:
                    if stale != "unreadable":
                        pytest.fail("non-ordinary discovery card contents must not be read")
                    raise PermissionError("test discovery card is unreadable")
                return read(path)

            monkeypatch.setattr(Path, "read_bytes", read_bytes)
            if stale == "indirect":
                monkeypatch.setattr(Path, "is_symlink", lambda path: path == card or is_symlink(path))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    monkeypatch.setenv(providers._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(registry))
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)
    if stale in ("missing", "missing-with-alternate"):
        monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "worktree-manager")
    if stale == "missing-with-alternate":
        (registry / "alternate.json").write_text(json.dumps({
            "schema_version": 1, "provider": "alternate", "command": ["alternate"], "minimum_version": "1.0.0",
        }), encoding="utf-8")
    if stale == "nested":
        context = dict(update_driver_cli._request_context(controller=True, cwd=home))
        assert Path(context["WORKTREE_MANAGER_ROOT"]) == root.resolve()

    selection = manager_recovery.controller_selection()
    assert selection.adoption is not None
    assert selection.adoption.root == root
    assert selection.adoption.command == (str(primary),)
    assert card not in dict(selection.adoption.evidence)
    if stale == "missing":
        evidence = home / "adoption.json"
        with pytest.raises(manager_recovery.RecoveryRefused, match="cannot verify advisory"):
            manager_recovery._write_adoption_evidence(selection.adoption, evidence, advisory_supported=False)
        assert not evidence.exists()
        manager_recovery._write_adoption_evidence(selection.adoption, evidence, advisory_supported=True)
        assert json.loads(evidence.read_bytes())["version"] == 2
    if stale in ("malformed", "nested"):
        card.write_text("{concurrent metadata repair", encoding="utf-8")
    elif stale not in ("missing", "missing-with-alternate", "nonregular"):
        replacement = _card(home)
        replacement["provider_root"] = str(root)
        card.write_text(json.dumps(replacement), encoding="utf-8")
    selection.verify()
    if stale == "missing-with-alternate":
        monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "alternate")
        assert manager_recovery.adopted_manager() is None
    if stale in ("missing", "noncanonical"):
        canonical = registry / "worktree-manager.json"
        canonical.write_text(json.dumps(_card(home)), encoding="utf-8")
        selection.verify()
        alternate = _card(home)
        alternate["provider"] = "alternate"
        canonical.write_text(json.dumps(alternate), encoding="utf-8")
        with pytest.raises(manager_recovery.RecoveryRefused):
            selection.verify()
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "alternate-manager")
    with pytest.raises(manager_recovery.RecoveryRefused, match="Selected control-plane provider"):
        manager_recovery.controller_selection()


@pytest.mark.parametrize("card_present", [True, False])
def test_layout_card_does_not_pin_profile_following_automatic_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, card_present: bool,
) -> None:
    layout = tmp_path / "layout-manager"
    registry = tmp_path / "providers"
    registry.mkdir()
    if card_present:
        (registry / "worktree-manager.json").write_text(json.dumps(_card(tmp_path)), encoding="utf-8")
    monkeypatch.setattr(providers, "_manager_application_root", lambda: layout)
    monkeypatch.setenv(providers._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(registry))
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    def context(*, automatic: bool) -> dict[str, str]:
        return dict(update_driver_cli._request_context(controller=True, cwd=tmp_path, automatic=automatic))

    assert "WORKTREE_MANAGER_ROOT" not in context(automatic=True)
    assert context(automatic=False)["WORKTREE_MANAGER_ROOT"] == str(layout.resolve())
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "cell-receipt.json"))
    assert context(automatic=True)["WORKTREE_MANAGER_ROOT"] == str((Path.home() / ".worktree-manager").resolve())
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", "explicit-manager")
    assert context(automatic=True)["WORKTREE_MANAGER_ROOT"] == str((tmp_path / "explicit-manager").resolve())
