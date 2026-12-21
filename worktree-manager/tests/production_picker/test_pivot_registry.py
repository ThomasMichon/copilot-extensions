"""Lifecycle and diagnostic tests for the strict Picker pivot registry."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import subprocess
import venv

from agent_procutil import no_window_kwargs
import pytest
from dropin_registry import (
    EntryDecision,
    EntryStatus,
    Finding,
    ScanAuthority,
    WarningTracker,
)
from plugin_activation import ActivationReport, ActivePlugin, ActivePluginRoot

from worktree_manager.production_picker.picker_tui import (
    pivot_manifest,
    pivot_registry_materialization,
    pivot_registry_scan,
    pivots,
)


def _command(root: Path, name: str = "sample") -> Path:
    suffix = ".cmd" if os.name == "nt" else ""
    command = root / "bin" / f"{name}{suffix}"
    command.parent.mkdir(parents=True, exist_ok=True)
    command.write_text("@exit /b 0\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n")
    if os.name != "nt":
        command.chmod(0o755)
    return command


def _template(
    root: Path,
    *,
    filename: str = "sample.json",
    label: str = "Sample",
    command: str = "sample",
) -> Path:
    path = root / "pivots" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "label": label,
                "list": [command, "list"],
            }
        ),
        encoding="utf-8",
    )
    return path


def _active_report(source: str, root: Path) -> ActivationReport:
    active = ActivePlugin(
        source=source,
        name=source.split("@", 1)[0],
        marketplace=source.split("@", 1)[1],
        root=root.resolve(),
        scopes=("global",),
    )
    return ActivationReport(
        authority=ScanAuthority.COMPLETE,
        decisions={source: EntryDecision.active(active)},
    )


def _active_reports(*items: tuple[str, Path]) -> ActivationReport:
    decisions = {}
    for source, root in items:
        active = ActivePlugin(
            source=source,
            name=source.split("@", 1)[0],
            marketplace=source.split("@", 1)[1],
            root=root.resolve(),
            scopes=("global",),
        )
        decisions[source] = EntryDecision.active(active)
    return ActivationReport(
        authority=ScanAuthority.COMPLETE,
        decisions=decisions,
    )


def test_active_plugin_materializes_attributed_absolute_command(tmp_path):
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root)
    registry = tmp_path / "pivots"

    report = pivots.scan_pivot_registry(
        registry,
        activation_report=_active_report(source, root),
    )

    entry = registry / "sample.json"
    assert [pivot.label for pivot in report.pivots] == ["Sample"]
    assert report.contributions[0].entry_class == "managed-plugin"
    payload = json.loads(entry.read_text(encoding="utf-8"))
    # The persisted file is a single unversioned registration bridge -- no
    # schema_version, no mutable plugin_root, no baked list/actions. Commands
    # and live roots are always resolved fresh on every scan.
    assert payload == {
        "plugin": source,
        "template": "sample.json",
    }


def test_active_plugin_materializes_all_distinct_live_roots(tmp_path):
    source = "sample@example-marketplace"
    installed = tmp_path / "installed"
    local = tmp_path / "local"
    _command(installed, "installed")
    _template(
        installed,
        filename="installed.json",
        label="Installed",
        command="installed",
    )
    _command(local, "local")
    _template(local, filename="local.json", label="Local", command="local")
    active = ActivePlugin(
        source=source,
        name="sample",
        marketplace="example-marketplace",
        root=local.resolve(),
        scopes=("global", "project:demo"),
        roots=(
            ActivePluginRoot(local.resolve(), ("project:demo",), "directory"),
            ActivePluginRoot(installed.resolve(), ("global",), "installed"),
        ),
    )

    report = pivots.scan_pivot_registry(
        tmp_path / "pivots",
        activation_report=ActivationReport(
            ScanAuthority.COMPLETE,
            {source: EntryDecision.active(active)},
        ),
    )

    assert [pivot.label for pivot in report.pivots] == ["Installed", "Local"]


@pytest.mark.parametrize("equivalent", [False, True])
def test_same_named_pivot_prefers_first_live_root(tmp_path, equivalent):
    source = "sample@example-marketplace"
    installed = tmp_path / "installed"
    local = tmp_path / "local"
    installed_name = "sample" if equivalent else "installed"
    local_name = "sample" if equivalent else "local"
    _command(installed, installed_name)
    _command(local, local_name)
    _template(
        installed,
        filename="shared.json",
        label="Same" if equivalent else "Installed",
        command=installed_name,
    )
    _template(
        local,
        filename="shared.json",
        label="Same" if equivalent else "Local",
        command=local_name,
    )
    active = ActivePlugin(
        source=source,
        name="sample",
        marketplace="example-marketplace",
        root=local.resolve(),
        scopes=("global", "project:demo"),
        roots=(
            ActivePluginRoot(local.resolve(), ("project:demo",), "directory"),
            ActivePluginRoot(installed.resolve(), ("global",), "installed"),
        ),
    )

    registry = tmp_path / "pivots"
    report = pivots.scan_pivot_registry(
        registry,
        activation_report=ActivationReport(
            ScanAuthority.COMPLETE,
            {source: EntryDecision.active(active)},
        ),
    )

    assert [pivot.label for pivot in report.pivots] == [
        "Same" if equivalent else "Local"
    ]
    assert Path(report.pivots[0].list_cmd[0]).resolve().is_relative_to(local.resolve())
    payload = json.loads((registry / "shared.json").read_text(encoding="utf-8"))
    assert payload == {
        "plugin": source,
        "template": "shared.json",
    }


def test_same_named_pivot_from_different_plugins_is_rejected(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    _command(first, "first")
    _command(second, "second")
    _template(first, filename="shared.json", command="first")
    _template(second, filename="shared.json", command="second")

    registry = tmp_path / "pivots"
    report = pivots.scan_pivot_registry(
        registry,
        activation_report=_active_reports(
            ("first@example-marketplace", first),
            ("second@example-marketplace", second),
        ),
    )

    assert report.pivots == []
    assert not (registry / "shared.json").exists()


def test_invalid_plugin_template_does_not_block_valid_peer(tmp_path):
    bad_source = "bad@example-marketplace"
    bad_root = tmp_path / "bad"
    _command(bad_root, "bad")
    _template(bad_root, filename="bad.json", label="Bad", command="bad")
    bad_template = bad_root / "pivots" / "bad.json"
    bad_payload = json.loads(bad_template.read_text(encoding="utf-8"))
    bad_payload["list"] = []
    bad_template.write_text(json.dumps(bad_payload), encoding="utf-8")

    good_source = "good@example-marketplace"
    good_root = tmp_path / "good"
    _command(good_root, "good")
    _template(good_root, filename="good.json", label="Good", command="good")
    registry = tmp_path / "pivots"

    report = pivots.scan_pivot_registry(
        registry,
        activation_report=_active_reports(
            (bad_source, bad_root),
            (good_source, good_root),
        ),
    )

    assert [pivot.label for pivot in report.pivots] == ["Good"]
    assert not (registry / "bad.json").exists()


def test_materializer_refreshes_append_only_without_overwriting(tmp_path):
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    template = _template(root)
    registry = tmp_path / "pivots"
    activation = _active_report(source, root)
    first = pivots.scan_pivot_registry(registry, activation_report=activation)
    assert first.active_entries
    assert not first.findings
    assert not (registry / "pivot-receipts.json").exists()
    entry = registry / "sample.json"
    before = entry.read_text(encoding="utf-8")

    # An ordinary template content edit (no root/version change) resolves
    # fresh at read time -- the pointer itself needs no rewrite at all.
    template.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "label": "Updated",
                "list": ["sample", "list"],
            }
        ),
        encoding="utf-8",
    )
    updated = pivots.scan_pivot_registry(registry, activation_report=activation)
    assert [pivot.label for pivot in updated.pivots] == ["Updated"]
    assert not updated.findings
    assert sorted(p.name for p in registry.glob("*.json")) == ["sample.json"]
    assert entry.read_text(encoding="utf-8") == before

    # A stray file that self-declares as our own artifact for this exact
    # plugin+template (matching schema_version/plugin/template), even if it
    # also still carries stale extra keys from before the pointer redesign,
    # is recognized as ours and normalized to the lean pointer in place --
    # never left stale, never forked into a duplicate.
    unreceipted = tmp_path / "unreceipted"
    unreceipted.mkdir()
    stray = unreceipted / "sample.json"
    stray.write_text(
        json.dumps(
            {
                "schema_version": pivot_manifest.MANAGED_SCHEMA_VERSION,
                "plugin": source,
                "plugin_root": str(root.resolve()),
                "template": "sample.json",
                "label": "Stale",
                "list": [str(_command(tmp_path / "operator"))],
            }
        ),
        encoding="utf-8",
    )
    report = pivots.scan_pivot_registry(
        unreceipted,
        activation_report=activation,
    )
    assert [pivot.label for pivot in report.pivots] == ["Updated"]
    assert not report.findings
    assert json.loads(stray.read_text(encoding="utf-8")) == {
        "plugin": source,
        "template": "sample.json",
    }


def test_hashed_legacy_manifest_is_inactive_and_never_shadows_bridge(tmp_path):
    """Hash-suffixed filenames (e.g. ``sample.95a04d7c2907.json``) are retired:
    marked inactive (identity-mismatch) and never allowed to shadow the single
    canonical ``sample.json`` registration bridge."""
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    command = _command(root)
    _template(root, label="Canonical")
    registry = tmp_path / "pivots"
    registry.mkdir()
    hashed = registry / "sample.95a04d7c2907.json"
    hashed.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "plugin": source,
                "plugin_root": str(root.resolve()),
                "template": "sample.json",
                "label": "StaleHashed",
                "list": [str(command.resolve()), "list"],
            }
        ),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(
        registry, activation_report=_active_report(source, root)
    )

    assert [pivot.label for pivot in report.pivots] == ["Canonical"]
    assert [item.entry.name for item in report.contributions] == ["sample.json"]
    assert any(
        finding.entry == str(hashed)
        and finding.status == "inactive"
        and finding.reason == "identity-mismatch"
        for finding in report.findings
    )


def test_registration_bridge_is_unchanged_across_plugin_root_moves(tmp_path):
    """A plugin root or version move resolves dynamically through
    plugin_activation without rewriting the single registration bridge."""
    source = "sample@example-marketplace"
    old_root = tmp_path / "plugin-v1"
    new_root = tmp_path / "plugin-v2"
    _command(old_root)
    _template(old_root, label="V1")
    _command(new_root)
    _template(new_root, label="V2")
    registry = tmp_path / "pivots"

    pivots.scan_pivot_registry(
        registry, activation_report=_active_report(source, old_root)
    )
    entry = registry / "sample.json"
    before = entry.read_text(encoding="utf-8")

    second = pivots.scan_pivot_registry(
        registry, activation_report=_active_report(source, new_root)
    )
    assert [pivot.label for pivot in second.pivots] == ["V2"]
    assert entry.read_text(encoding="utf-8") == before
    assert sorted(p.name for p in registry.glob("*.json")) == ["sample.json"]


def test_operator_identity_wins_over_append_only_managed_sibling(tmp_path):
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root, label="Same")
    registry = tmp_path / "pivots"
    registry.mkdir()
    operator_command = _command(tmp_path / "operator")
    operator = registry / "sample.json"
    operator.write_text(
        json.dumps({"label": "Same", "list": [str(operator_command)]}),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(
        registry,
        activation_report=_active_report(source, root),
    )

    assert len(report.contributions) == 1
    assert report.contributions[0].entry == operator
    assert report.contributions[0].entry_class == "operator"
    # The operator's file owns the canonical "sample.json" slot outright --
    # the materializer refuses to publish anywhere else, so there is no
    # forked duplicate file (and no "duplicate" finding) at all.
    assert sorted(p.name for p in registry.glob("*.json")) == ["sample.json"]


def test_absent_entry_publication_race_never_overwrites_operator(
    tmp_path, monkeypatch
):
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root)
    registry = tmp_path / "pivots"
    operator_command = _command(tmp_path / "operator")
    target = registry / "sample.json"
    original_link = os.link
    raced = {"done": False}

    def race_link(source_path, destination_path):
        if Path(destination_path) == target and not raced["done"]:
            raced["done"] = True
            target.write_text(
                json.dumps(
                    {"label": "Operator", "list": [str(operator_command)]}
                ),
                encoding="utf-8",
            )
        return original_link(source_path, destination_path)

    monkeypatch.setattr(pivot_registry_materialization.os, "link", race_link)
    report = pivots.scan_pivot_registry(
        registry,
        activation_report=_active_report(source, root),
    )

    assert json.loads(target.read_text(encoding="utf-8"))["label"] == "Operator"
    assert [pivot.label for pivot in report.pivots] == ["Operator"]
    assert report.entry_classes[str(target)] == "operator"


def test_disabled_plugin_is_not_restored_and_withdraws_prior(tmp_path):
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root)
    registry = tmp_path / "pivots"
    first = pivots.scan_pivot_registry(
        registry,
        activation_report=_active_report(source, root),
    )

    disabled = pivots.scan_pivot_registry(
        registry,
        previous=first.active_entries,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )
    assert disabled.active_entries == {}
    assert disabled.findings[0].reason == "not-enabled"

    empty_registry = tmp_path / "empty"
    not_restored = pivots.scan_pivot_registry(
        empty_registry,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )
    assert not empty_registry.exists()
    assert not_restored.authority is ScanAuthority.ABSENT


def test_missing_command_and_root_mismatch_are_inactive(tmp_path):
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _template(root)
    registry = tmp_path / "pivots"
    report = pivots.scan_pivot_registry(
        registry,
        activation_report=_active_report(source, root),
    )
    assert not report.active_entries
    assert report.findings[0].reason == "missing-target"

    command = _command(root)
    report = pivots.scan_pivot_registry(
        registry,
        activation_report=_active_report(source, root),
    )
    assert report.active_entries
    active_entry = report.contributions[0].entry
    payload = json.loads(active_entry.read_text(encoding="utf-8"))
    payload["plugin_root"] = str(tmp_path / "other")
    active_entry.write_text(json.dumps(payload), encoding="utf-8")
    tampered = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=_active_report(source, root),
    )
    assert tampered.active_entries == {}
    assert tampered.findings[0].reason == "invalid-entry"

    active_entry.write_text(
        json.dumps(
            {
                "schema_version": pivot_manifest.MANAGED_SCHEMA_VERSION,
                "plugin": source,
                "plugin_root": str(tmp_path / "other"),
                "template": "sample.json",
            }
        ),
        encoding="utf-8",
    )
    mismatch = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=_active_report(source, root),
    )
    assert mismatch.active_entries == {}
    assert mismatch.findings[0].reason == "identity-mismatch"
    assert command.exists()


def test_symlinked_template_is_target_unusable(tmp_path):
    """The scan path re-reads the template fresh on every scan (it is the
    live source of the contribution, not just a materialization-time input),
    so it must be just as hard to redirect via a symlinked template file as
    materialization's own candidate scan already requires."""
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root)
    registry = tmp_path / "pivots"
    activation = _active_report(source, root)
    pivots.scan_pivot_registry(registry, activation_report=activation)

    outside = tmp_path / "outside" / "evil.json"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text(
        json.dumps({"schema_version": 1, "label": "Evil", "list": ["sample"]}),
        encoding="utf-8",
    )
    template_path = root / "pivots" / "sample.json"
    template_path.unlink()
    try:
        template_path.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")

    tampered = pivots.scan_pivot_registry(
        registry, materialize=False, activation_report=activation
    )

    assert tampered.active_entries == {}
    assert tampered.findings[0].reason == "target-unusable"


def test_tampered_pointer_shape_is_invalid_entry(tmp_path):
    """Under the pointer redesign there is no baked ``list`` command left on
    disk to tamper with -- commands are always resolved fresh from the
    identity-verified template. Adding stray keys to the persisted pointer
    (the only thing an on-disk tamper *can* touch) is instead rejected by the
    strict pointer key-set check."""
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root)
    registry = tmp_path / "pivots"
    report = pivots.scan_pivot_registry(
        registry,
        activation_report=_active_report(source, root),
    )
    assert report.active_entries
    entry = registry / "sample.json"
    payload = json.loads(entry.read_text(encoding="utf-8"))
    payload["list"] = [str(_command(tmp_path / "other", "other"))]
    entry.write_text(json.dumps(payload), encoding="utf-8")

    tampered = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=_active_report(source, root),
    )
    assert tampered.active_entries == {}
    assert tampered.findings[0].reason == "invalid-entry"


def test_tampered_pointer_template_name_is_missing_target(tmp_path):
    """Tampering the pointer's ``template`` to name a file that does not
    exist under the identity-verified ``plugin_root`` is caught as
    missing-target -- it can never be redirected to unintended content
    because the template is always re-read from the plugin's own root."""
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root)
    registry = tmp_path / "pivots"
    report = pivots.scan_pivot_registry(
        registry,
        activation_report=_active_report(source, root),
    )
    assert report.active_entries
    entry = registry / "sample.json"
    payload = json.loads(entry.read_text(encoding="utf-8"))
    payload["template"] = "does-not-exist.json"
    entry.write_text(json.dumps(payload), encoding="utf-8")

    tampered = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=_active_report(source, root),
    )
    assert tampered.active_entries == {}
    assert tampered.findings[0].reason == "identity-mismatch"

    missing = registry / "does-not-exist.json"
    missing.write_text(
        json.dumps({"plugin": source, "template": "does-not-exist.json"}),
        encoding="utf-8",
    )
    entry.unlink()
    missing_report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=_active_report(source, root),
    )
    assert missing_report.active_entries == {}
    assert missing_report.findings[0].reason == "missing-target"


def test_managed_relative_command_cannot_escape_plugin_root(tmp_path):
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    outside = _command(tmp_path / "outside", "tool")
    relative = os.path.relpath(outside, root)
    _template(root, command=relative)
    registry = tmp_path / "pivots"

    report = pivots.scan_pivot_registry(
        registry,
        activation_report=_active_report(source, root),
    )

    assert not report.active_entries
    assert report.findings[0].reason == "target-unusable"
    assert "escapes" in report.findings[0].detail


def test_dot_relative_commands_resolve_in_their_authority_root(
    tmp_path, monkeypatch
):
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    root.mkdir()
    command_name = "tool.cmd" if os.name == "nt" else "tool"
    relative_command = f"./{command_name}"
    managed_command = root / command_name
    managed_command.write_text(
        "@exit /b 0\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n"
    )
    if os.name != "nt":
        managed_command.chmod(0o755)
    _template(root, command=relative_command)
    managed = pivots.scan_pivot_registry(
        tmp_path / "managed",
        activation_report=_active_report(source, root),
    )
    assert Path(managed.pivots[0].list_cmd[0]) == managed_command.resolve()

    operator_root = tmp_path / "operator"
    operator_root.mkdir()
    operator_command = operator_root / command_name
    operator_command.write_text(
        "@exit /b 0\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n"
    )
    if os.name != "nt":
        operator_command.chmod(0o755)
    registry = operator_root / "pivots"
    registry.mkdir()
    (registry / "operator.json").write_text(
        json.dumps({"label": "Operator", "list": [relative_command]}),
        encoding="utf-8",
    )
    monkeypatch.chdir(operator_root)
    operator = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )
    assert Path(operator.pivots[0].list_cmd[0]) == operator_command.resolve()


def test_symlinked_executable_validates_target_and_preserves_invocation_path(tmp_path):
    root = tmp_path / "commands"
    real = _command(root, "real")
    suffix = ".cmd" if os.name == "nt" else ""
    linked = root / "bin" / f"linked{suffix}"
    try:
        linked.symlink_to(real)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")
    registry = tmp_path / "pivots"
    registry.mkdir()
    (registry / "operator.json").write_text(
        json.dumps({"label": "Operator", "list": [str(linked)]}),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )

    assert Path(report.pivots[0].list_cmd[0]) == linked.absolute()


@pytest.mark.skipif(os.name == "nt", reason="POSIX virtual environments use symlinked interpreters")
def test_symlinked_virtual_environment_interpreter_keeps_its_environment(tmp_path):
    environment = tmp_path / "owner"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
    interpreter = environment / "bin" / "python"
    assert interpreter.is_symlink()
    command = pivot_registry_materialization._resolve_command([
        str(interpreter), "-c", "import sys; print(sys.prefix)",
    ])
    child_env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("PYTHON") and key not in ("VIRTUAL_ENV", "__PYVENV_LAUNCHER__")
    }
    result = subprocess.run(
        command, capture_output=True, text=True, check=True, timeout=15,
        env=child_env, **no_window_kwargs(),
    )
    assert Path(result.stdout.strip()) == environment


def test_malformed_operator_peer_does_not_block_valid_operator(tmp_path):
    registry = tmp_path / "pivots"
    registry.mkdir()
    command = _command(tmp_path / "commands")
    valid = registry / "valid.json"
    valid.write_text(
        json.dumps({"label": "Valid", "list": [str(command)]}),
        encoding="utf-8",
    )
    (registry / "bad.json").write_text("{", encoding="utf-8")

    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )

    assert [pivot.label for pivot in report.pivots] == ["Valid"]
    assert report.entry_classes[str(valid)] == "operator"
    assert [finding.reason for finding in report.findings] == ["invalid-entry"]


def test_unattributed_action_target_is_validated(tmp_path):
    registry = tmp_path / "pivots"
    registry.mkdir()
    command = _command(tmp_path / "commands")
    entry = registry / "operator.json"
    entry.write_text(
        json.dumps(
            {
                "label": "Operator",
                "list": [str(command)],
                "actions": [
                    {"label": "Broken", "run": ["definitely-missing-command"]}
                ],
            }
        ),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )

    assert report.active_entries == {}
    assert report.findings[0].reason == "missing-target"


def test_unattributed_create_action_target_is_resolved(tmp_path):
    # Mirrors test_unattributed_action_target_is_validated, but for the
    # Phase B pivot-level `create_action.run` -- the materializer's rewriter
    # must resolve/validate it exactly like a row-scoped action's `run`.
    registry = tmp_path / "pivots"
    registry.mkdir()
    list_command = _command(tmp_path / "commands", name="list")
    create_command = _command(tmp_path / "commands", name="create")
    entry = registry / "operator.json"
    entry.write_text(
        json.dumps(
            {
                "label": "Operator",
                "list": [str(list_command)],
                "create_action": {
                    "label": "New",
                    "run": [str(create_command), "{field.title}"],
                },
            }
        ),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )

    [pivot] = report.pivots
    assert pivot.create_action is not None
    assert pivot.create_action.run == (str(create_command.resolve()), "{field.title}")


def test_unattributed_create_action_options_command_target_is_resolved(tmp_path):
    # Mirrors test_unattributed_create_action_target_is_resolved, but for a
    # field's `options_command` (Phase B item 3) -- it must resolve/validate
    # exactly like `create_action.run` does.
    registry = tmp_path / "pivots"
    registry.mkdir()
    list_command = _command(tmp_path / "commands", name="list")
    create_command = _command(tmp_path / "commands", name="create")
    vocab_command = _command(tmp_path / "commands", name="vocabulary")
    entry = registry / "operator.json"
    entry.write_text(
        json.dumps(
            {
                "label": "Operator",
                "list": [str(list_command)],
                "create_action": {
                    "label": "New",
                    "run": [str(create_command), "{field.title}"],
                    "fields": [
                        {"name": "criteria", "type": "multichoice",
                         "options_command": [str(vocab_command), "--json"]},
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )

    [pivot] = report.pivots
    field = pivot.create_action.fields[0]
    assert field["options_command"] == (str(vocab_command.resolve()), "--json")


def test_unattributed_create_action_options_command_missing_target_is_validated(tmp_path):
    registry = tmp_path / "pivots"
    registry.mkdir()
    command = _command(tmp_path / "commands")
    entry = registry / "operator.json"
    entry.write_text(
        json.dumps(
            {
                "label": "Operator",
                "list": [str(command)],
                "create_action": {
                    "label": "New", "run": [str(command)],
                    "fields": [
                        {"name": "criteria", "type": "multichoice",
                         "options_command": ["definitely-missing-vocab-command"]},
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )

    assert report.active_entries == {}
    assert report.findings[0].reason == "missing-target"


@pytest.mark.parametrize("missing", [None, "run", "options_command"])
def test_configuration_form_commands_are_resolved_and_validated(tmp_path, missing):
    registry = tmp_path / "pivots"
    registry.mkdir()
    command = _command(tmp_path / "commands")
    form = {
        "label": "Controls", "run": [str(command), "{field.pool}"],
        "fields": [{"name": "pool", "type": "choice",
                    "options_command": [str(command), "options"]}],
    }
    if missing == "run":
        form["run"] = ["definitely-missing-config-apply"]
    elif missing == "options_command":
        form["fields"][0]["options_command"] = ["definitely-missing-config-options"]
    (registry / "local.json").write_text(json.dumps({
        "config_sections": [{"label": "Controls", "run": [str(command)],
                             "configure_action": form}],
    }), encoding="utf-8")
    report = pivots.scan_pivot_registry(
        registry, materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )
    if missing:
        assert report.active_entries == {}
        assert report.findings[0].reason == "missing-target"
    else:
        [section] = report.config_sections
        assert section.configure_action.run == (str(command.resolve()), "{field.pool}")
        assert section.configure_action.fields[0]["options_command"] == (
            str(command.resolve()), "options",
        )


def test_unattributed_create_action_missing_target_is_validated(tmp_path):
    registry = tmp_path / "pivots"
    registry.mkdir()
    command = _command(tmp_path / "commands")
    entry = registry / "operator.json"
    entry.write_text(
        json.dumps(
            {
                "label": "Operator",
                "list": [str(command)],
                "create_action": {
                    "label": "New", "run": ["definitely-missing-create-command"],
                },
            }
        ),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )

    assert report.active_entries == {}
    assert report.findings[0].reason == "missing-target"


def test_unattributed_create_action_malformed_run_does_not_abort_scan(tmp_path):
    # A `create_action.run` shape `_as_argv` would reject (not a non-empty
    # array of strings) must raise ManifestError -- sinking only this one
    # manifest -- rather than an uncaught TypeError/KeyError from
    # `_resolve_command` aborting the whole registry scan.
    registry = tmp_path / "pivots"
    registry.mkdir()
    ok_command = _command(tmp_path / "commands", name="ok")
    (registry / "ok.json").write_text(
        json.dumps({"label": "Ok", "list": [str(ok_command)]}), encoding="utf-8",
    )
    for bad_run in (42, {"command": "x"}, [], ["", "x"]):
        bad_path = registry / "bad.json"
        bad_path.write_text(
            json.dumps({
                "label": "Bad", "list": [str(ok_command)],
                "create_action": {"label": "New", "run": bad_run},
            }),
            encoding="utf-8",
        )

        report = pivots.scan_pivot_registry(
            registry,
            materialize=False,
            activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
        )

        assert [p.label for p in report.pivots] == ["Ok"]


def test_unattributed_create_action_invalid_path_does_not_abort_scan(tmp_path):
    # An embedded NUL must sink only this manifest, not abort valid peers.
    registry = tmp_path / "pivots"
    registry.mkdir()
    ok_command = _command(tmp_path / "commands", name="ok")
    (registry / "ok.json").write_text(
        json.dumps({"label": "Ok", "list": [str(ok_command)]}), encoding="utf-8",
    )
    (registry / "bad.json").write_text(
        json.dumps({
            "label": "Bad", "list": [str(ok_command)],
            "create_action": {"label": "New", "run": ["bad\x00cmd"]},
        }),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )

    assert [p.label for p in report.pivots] == ["Ok"]


def test_superseded_v2_manifest_resolves_from_live_template(tmp_path):
    """A pre-existing on-disk file from before the pointer redesign (full
    baked content, schema_version 2) keeps working -- advisory, prunable,
    and resolved fresh from the live template (not its own stale baked
    label) -- rather than breaking outright; the materializer never
    republishes at the old schema version."""
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    command = _command(root)
    _template(root)
    registry = tmp_path / "pivots"
    registry.mkdir()
    legacy = registry / "sample.json"
    legacy.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "plugin": source,
                "plugin_root": str(root.resolve()),
                "template": "sample.json",
                "label": "Legacy",
                "list": [str(command.resolve()), "list"],
            }
        ),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=_active_report(source, root),
    )

    assert [pivot.label for pivot in report.pivots] == ["Sample"]
    assert report.entry_classes[str(legacy)] == "unknown-legacy"
    assert any(
        finding.reason == "legacy-unattributed" for finding in report.findings
    )


def test_superseded_v2_manifest_deactivates_with_its_plugin(tmp_path):
    """Unlike an unattributed manifest, a v2 legacy entry is NOT a bypass of
    activation/root identity verification: a disabled plugin (or a root that
    no longer matches) deactivates it exactly like a current pointer."""
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root)
    registry = tmp_path / "pivots"
    registry.mkdir()
    legacy = registry / "sample.json"
    legacy.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "plugin": source,
                "plugin_root": str(root.resolve()),
                "template": "sample.json",
                "label": "Legacy",
                "list": ["stale-command"],
            }
        ),
        encoding="utf-8",
    )

    disabled = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )

    assert disabled.active_entries == {}
    assert disabled.findings[0].entry == str(legacy)
    assert disabled.findings[0].reason == "not-enabled"


def test_known_legacy_is_activation_gated_and_advisory(tmp_path):
    source = "agent-bridge@copilot-extensions"
    root = tmp_path / "agent-bridge"
    _command(root, "agent-bridge")
    template = _template(
        root,
        filename="agent-bridge.json",
        label="Bridges",
        command="agent-bridge",
    )
    registry = tmp_path / "pivots"
    registry.mkdir()
    entry = registry / template.name
    entry.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")

    active = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=_active_report(source, root),
    )
    assert [pivot.label for pivot in active.pivots] == ["Bridges"]
    assert active.findings[0].reason == "legacy-unattributed"
    assert active.entry_classes[str(entry)] == "legacy-plugin"

    disabled = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        previous=active.active_entries,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )
    assert disabled.active_entries == {}
    assert disabled.findings[0].reason == "not-enabled"


def test_unknown_legacy_remains_advisory_and_report_only(tmp_path):
    registry = tmp_path / "pivots"
    registry.mkdir()
    command = _command(tmp_path / "commands")
    entry = registry / "third-party.json"
    entry.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "label": "Third Party",
                "list": [str(command)],
            }
        ),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )
    assert [pivot.label for pivot in report.pivots] == ["Third Party"]
    assert report.entry_classes[str(entry)] == "unknown-legacy"
    assert report.findings[0].reason == "legacy-unattributed"
    assert "will not remove" in report.findings[0].remedy


def test_absence_withdraws_and_registry_uncertainty_retains(tmp_path, monkeypatch):
    registry = tmp_path / "pivots"
    registry.mkdir()
    command = _command(tmp_path / "commands")
    entry = registry / "operator.json"
    entry.write_text(
        json.dumps({"label": "Operator", "list": [str(command)]}),
        encoding="utf-8",
    )
    activation = ActivationReport(ScanAuthority.COMPLETE, {})
    first = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=activation,
    )
    original_iterdir = Path.iterdir

    def unreadable(path: Path):
        if path == registry:
            raise OSError("permission denied")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", unreadable)
    uncertain = pivots.scan_pivot_registry(
        registry,
        previous=first.active_entries,
        materialize=False,
        activation_report=activation,
    )
    assert uncertain.authority is ScanAuthority.INDETERMINATE
    assert uncertain.active_entries == first.active_entries
    monkeypatch.undo()

    entry.unlink()
    absent_entry = pivots.scan_pivot_registry(
        registry,
        previous=first.active_entries,
        materialize=False,
        activation_report=activation,
    )
    assert absent_entry.authority is ScanAuthority.COMPLETE
    assert absent_entry.active_entries == {}

    absent_registry = pivots.scan_pivot_registry(
        tmp_path / "absent",
        previous=first.active_entries,
        materialize=False,
        activation_report=activation,
    )
    assert absent_registry.authority is ScanAuthority.ABSENT
    assert absent_registry.active_entries == {}


def test_activation_uncertainty_retains_prior_but_not_fresh(tmp_path):
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root)
    registry = tmp_path / "pivots"
    active = _active_report(source, root)
    first = pivots.scan_pivot_registry(registry, activation_report=active)

    uncertain = ActivationReport(
        authority=ScanAuthority.INDETERMINATE,
        decisions=active.decisions,
    )
    retained = pivots.scan_pivot_registry(
        registry,
        previous=first.active_entries,
        materialize=False,
        activation_report=uncertain,
    )
    assert retained.active_entries == first.active_entries
    assert retained.findings[0].reason == "entry-indeterminate"

    fresh_registry = tmp_path / "fresh"
    fresh = pivots.scan_pivot_registry(
        fresh_registry,
        previous={},
        activation_report=uncertain,
    )
    assert not fresh_registry.exists()
    assert fresh.active_entries == {}


def test_duplicate_identity_isolated_and_activation_ambiguity_propagates(tmp_path):
    registry = tmp_path / "pivots"
    registry.mkdir()
    command = _command(tmp_path / "commands")
    for name in ("a", "b"):
        (registry / f"{name}.json").write_text(
            json.dumps({"label": "Same", "list": [str(command)]}),
            encoding="utf-8",
        )
    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )
    assert [pivot.label for pivot in report.pivots] == ["Same"]
    assert (
        report.snapshot.decisions[str(registry / "b.json")].status
        is EntryStatus.INACTIVE
    )
    assert report.findings[0].reason == "duplicate"

    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root)
    managed_registry = tmp_path / "managed"
    first = pivots.scan_pivot_registry(
        managed_registry,
        activation_report=_active_report(source, root),
    )
    ambiguous = ActivationReport(
        authority=ScanAuthority.COMPLETE,
        decisions={
            source: EntryDecision.inactive(
                Finding(
                    registry="plugin-activation",
                    entry="settings",
                    status="inactive",
                    reason="root-ambiguous",
                    owner=source,
                )
            )
        },
    )
    withdrawn = pivots.scan_pivot_registry(
        managed_registry,
        previous=first.active_entries,
        materialize=False,
        activation_report=ambiguous,
    )
    assert withdrawn.active_entries == {}
    assert withdrawn.findings[0].reason == "root-ambiguous"


def test_warning_cap_dedup_and_exhaustive_json(tmp_path, monkeypatch, caplog):
    registry = tmp_path / "pivots"
    registry.mkdir()
    for index in range(3):
        (registry / f"{index}.json").write_text("{", encoding="utf-8")
    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )
    monkeypatch.setattr(
        pivot_registry_scan,
        "_WARNING_TRACKER",
        WarningTracker(limit=1, repeat_after_seconds=3600),
    )

    with caplog.at_level(logging.WARNING, logger="agent-worktrees"):
        pivots.warn_pivot_findings(report)
    assert sum("reason=" in record.message for record in caplog.records) == 1
    assert any(
        "additional findings suppressed" in record.message
        for record in caplog.records
    )
    caplog.clear()
    pivots.warn_pivot_findings(report)
    assert not caplog.records

    payload = report.to_dict()
    assert payload["authority"] == "complete"
    assert len(payload["findings"]) == 3
    assert all(finding["remedy"] for finding in payload["findings"])


def test_doctor_human_render_matches_exhaustive_json(tmp_path, capsys):
    from agent_worktrees.doctor_render import render_dropin_registry_report

    registry = tmp_path / "pivots"
    registry.mkdir()
    (registry / "bad.json").write_text("{", encoding="utf-8")
    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )
    payload = report.to_dict()

    render_dropin_registry_report("Picker pivots", payload)
    rendered = capsys.readouterr().out
    for finding in payload["findings"]:
        assert finding["entry"] in rendered
        assert finding["reason"] in rendered
        assert finding["remedy"] in rendered


def test_scanner_generated_entry_finding_gets_exact_remedy(tmp_path):
    registry = tmp_path / "pivots"
    registry.mkdir()
    directory_entry = registry / "not-a-file.json"
    directory_entry.mkdir()

    report = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )

    assert report.findings[0].entry == str(directory_entry)
    assert report.findings[0].reason == "invalid-entry"
    assert str(directory_entry) in report.findings[0].remedy
