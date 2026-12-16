from __future__ import annotations

import json
import os
from types import SimpleNamespace
from pathlib import Path

import pytest

from agent_codespaces import __main__ as cli
from agent_codespaces import connection_owner
from agent_codespaces.config import (
    CodespacesConfig,
    ConnectionOwnerConfig,
    CredentialsConfig,
    CredentialSourceConfig,
)
from agent_codespaces.installer_readiness import emit, evaluate
from agent_codespaces.owner_identity import runtime_barrier_issue


@pytest.fixture(autouse=True)
def runtime_dir(monkeypatch, tmp_path):
    """Keep readiness hermetic from the host's real owner runtime directory."""
    runtime = tmp_path / "runtime"
    monkeypatch.setattr(connection_owner, "RUNTIME_DIR", runtime)
    return runtime


def _provider_reports(*, plugin_findings=(), active_configs=(), config_d_findings=()):
    return SimpleNamespace(
        active_plugins=SimpleNamespace(
            active_configs=active_configs,
            findings=plugin_findings,
        ),
        config_d=SimpleNamespace(findings=config_d_findings),
        active_configs=active_configs,
    )


def test_no_configuration_is_empty_without_requiring_live_instance(capsys):
    result = evaluate(
        auth_findings=[],
        registry_findings=[],
        config_issues=[],
        configured=False,
    )

    assert result["state"] == "configuration-empty"
    assert "live CodeSpace is not required" in result["detail"]
    assert emit(result) == 0
    assert json.loads(capsys.readouterr().out) == result


def test_valid_configuration_is_ready_without_instance_probe():
    result = evaluate(
        auth_findings=[],
        registry_findings=[],
        config_issues=[],
        configured=True,
    )

    assert result["state"] == "ready"
    assert "live CodeSpace instance is not required" in result["detail"]


def test_superseded_pointer_is_a_nonblocking_readiness_advisory():
    result = evaluate(
        auth_findings=[],
        registry_findings=[],
        registry_advisories=["provider pointer: superseded"],
        config_issues=[],
        configured=True,
    )

    assert result["state"] == "ready"
    assert "provider pointer: superseded" in result["detail"]


def test_runtime_prerequisite_failure_is_not_configuration_empty(capsys):
    result = evaluate(
        auth_findings=["gh CLI not found"],
        registry_findings=[],
        config_issues=[],
        configured=False,
    )

    assert result["state"] == "failed"
    assert "agent-codespaces doctor" in result["detail"]
    assert emit(result) == 1
    assert json.loads(capsys.readouterr().out)["state"] == "failed"


def test_payload_command_uses_read_only_health_surfaces(monkeypatch, capsys):
    reports = _provider_reports()
    merged_reports = []
    monkeypatch.setattr(cli, "_gh_auth_preflight", lambda: [])
    monkeypatch.setattr(cli, "scan_config_providers", lambda: reports)
    monkeypatch.setattr(
        cli,
        "load_merged_config",
        lambda *, provider_reports: (
            merged_reports.append(provider_reports) or CodespacesConfig()
        ),
    )
    monkeypatch.setattr(cli, "load_adopted_repos", lambda: [])

    assert cli._cmd_installer_readiness() == 0
    assert merged_reports == [reports]
    assert json.loads(capsys.readouterr().out)["state"] == "configuration-empty"


def test_unconfigured_machine_never_probes_gh_auth(monkeypatch, capsys):
    """An unattended maintenance sweep (agent-machines' runtime-spot-check)
    probes every INSTALLED runtime plugin regardless of per-repo enablement --
    a machine that has never adopted CodeSpaces must not be forced to hold a
    CodeSpace-scoped gh token (or gh at all) just to report healthy. Simulate
    a gh auth preflight that WOULD fail (missing codespace scope) and confirm
    it's never even called when nothing is configured/adopted.
    """
    reports = _provider_reports()
    preflight_calls = []

    def _would_fail_preflight():
        preflight_calls.append(1)
        return ["gh token is missing the 'codespace' scope"]

    monkeypatch.setattr(cli, "_gh_auth_preflight", _would_fail_preflight)
    monkeypatch.setattr(cli, "scan_config_providers", lambda: reports)
    monkeypatch.setattr(cli, "load_merged_config", lambda **_: CodespacesConfig())
    monkeypatch.setattr(cli, "load_adopted_repos", lambda: [])

    assert cli._cmd_installer_readiness() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "configuration-empty"
    assert not preflight_calls
    assert "was not checked" in result["detail"]
    assert "not required until this plugin is actually configured" in result["detail"]


def test_configured_machine_still_fails_on_missing_gh_scope(monkeypatch, capsys):
    """The inverse of the above: a machine that HAS adopted CodeSpaces
    somewhere must still fail readiness on a genuine gh auth/scope
    regression -- the fix only skips the preflight when unconfigured, it
    never weakens the check for a machine that actually needs it.
    """
    reports = _provider_reports()
    monkeypatch.setattr(
        cli,
        "_gh_auth_preflight",
        lambda: ["gh token is missing the 'codespace' scope"],
    )
    monkeypatch.setattr(cli, "scan_config_providers", lambda: reports)
    monkeypatch.setattr(cli, "load_merged_config", lambda **_: CodespacesConfig())
    monkeypatch.setattr(
        cli,
        "load_adopted_repos",
        lambda: [SimpleNamespace(path=Path("standard-repo"))],
    )

    assert cli._cmd_installer_readiness() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "failed"
    assert "codespace" in result["detail"]


def test_adopted_standard_repo_without_supplemental_config_is_ready(
    monkeypatch, capsys
):
    reports = _provider_reports()
    monkeypatch.setattr(cli, "_gh_auth_preflight", lambda: [])
    monkeypatch.setattr(cli, "scan_config_providers", lambda: reports)
    monkeypatch.setattr(
        cli, "load_merged_config", lambda **_: CodespacesConfig(),
    )
    monkeypatch.setattr(
        cli,
        "load_adopted_repos",
        lambda: [SimpleNamespace(path=Path("standard-repo"))],
    )

    assert cli._cmd_installer_readiness() == 0
    assert json.loads(capsys.readouterr().out)["state"] == "ready"


def test_malformed_supplemental_config_still_fails(monkeypatch, capsys):
    reports = _provider_reports()
    merged = CodespacesConfig(
        source_paths=[Path("configured-repo")],
        credentials=CredentialsConfig(
            sources={
                "github": CredentialSourceConfig(enabled=True),
            }
        ),
    )
    monkeypatch.setattr(cli, "_gh_auth_preflight", lambda: [])
    monkeypatch.setattr(cli, "scan_config_providers", lambda: reports)
    monkeypatch.setattr(cli, "load_merged_config", lambda **_: merged)
    monkeypatch.setattr(cli, "load_adopted_repos", lambda: [])

    assert cli._cmd_installer_readiness() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "failed"
    assert "no allowed_hosts" in result["detail"]


def test_active_plugin_declaration_finding_fails_readiness(monkeypatch, capsys):
    finding = SimpleNamespace(
        owner="sample-harness@example-marketplace",
        entry=Path("plugin") / "plugin.json",
        reason="missing-target",
        target=Path("plugin") / "references" / "config.yaml",
        remedy="Fix codespaceConfig in plugin.json.",
    )
    reports = _provider_reports(plugin_findings=(finding,))
    monkeypatch.setattr(cli, "_gh_auth_preflight", lambda: [])
    monkeypatch.setattr(cli, "scan_config_providers", lambda: reports)
    monkeypatch.setattr(
        cli, "load_merged_config", lambda **_: CodespacesConfig(),
    )
    monkeypatch.setattr(cli, "load_adopted_repos", lambda: [])

    assert cli._cmd_installer_readiness() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "failed"
    assert "sample-harness@example-marketplace" in result["detail"]
    assert "missing-target" in result["detail"]


def test_stale_pointer_for_active_declaration_does_not_block_readiness(
    monkeypatch, capsys
):
    owner = "sample-harness@example-marketplace"
    active = SimpleNamespace(owner=owner)
    stale = SimpleNamespace(
        owner=owner,
        entry=Path("config.d") / "sample.json",
        reason="missing-target",
        target=Path("old-plugin") / "config.yaml",
        remedy="Remove the stale compatibility pointer.",
    )
    reports = _provider_reports(
        active_configs=(active,),
        config_d_findings=(stale,),
    )
    monkeypatch.setattr(cli, "_gh_auth_preflight", lambda: [])
    monkeypatch.setattr(cli, "scan_config_providers", lambda: reports)
    monkeypatch.setattr(
        cli,
        "load_merged_config",
        lambda **_: CodespacesConfig(source_paths=[Path("plugin-config")]),
    )
    monkeypatch.setattr(cli, "load_adopted_repos", lambda: [])

    assert cli._cmd_installer_readiness() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "ready"
    assert owner in result["detail"]
    assert "missing-target" in result["detail"]


def _unconfigured_cli(monkeypatch):
    monkeypatch.setattr(cli, "_gh_auth_preflight", lambda: [])
    monkeypatch.setattr(cli, "scan_config_providers", _provider_reports)
    monkeypatch.setattr(cli, "load_merged_config", lambda **_: CodespacesConfig())
    monkeypatch.setattr(cli, "load_adopted_repos", lambda: [])


def test_missing_runtime_dir_is_not_a_barrier_and_is_not_created(
    monkeypatch, capsys, runtime_dir,
):
    _unconfigured_cli(monkeypatch)

    assert runtime_barrier_issue() is None
    assert cli._cmd_installer_readiness() == 0
    assert json.loads(capsys.readouterr().out)["state"] == "configuration-empty"
    assert not os.path.lexists(runtime_dir)


def test_foreign_owned_runtime_dir_fails_readiness(monkeypatch, capsys, runtime_dir):
    from agent_procutil import _daemon_instance_store as store

    def foreign(path, **_):
        raise OSError("daemon instance path has a foreign owner")

    runtime_dir.mkdir()
    monkeypatch.setattr(store, "_plain", foreign)
    _unconfigured_cli(monkeypatch)

    assert cli._cmd_installer_readiness() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "failed"
    assert str(runtime_dir) in result["detail"]
    assert "foreign owner" in result["detail"]


def test_corrupt_legacy_exclusion_evidence_fails_readiness(
    monkeypatch, capsys, runtime_dir,
):
    runtime_dir.mkdir(mode=0o700)
    evidence = runtime_dir / "connection-owner.predecessors.json"
    evidence.write_bytes(b"{")
    evidence.chmod(0o600)
    _unconfigured_cli(monkeypatch)

    assert cli._cmd_installer_readiness() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "failed"
    assert str(runtime_dir) in result["detail"]
    assert "Expecting property name" in result["detail"]


def test_disabled_connection_owner_ignores_broken_runtime_barrier(
    monkeypatch, capsys, runtime_dir,
):
    runtime_dir.mkdir(mode=0o700)
    evidence = runtime_dir / "connection-owner.predecessors.json"
    evidence.write_bytes(b"{")
    evidence.chmod(0o600)
    _unconfigured_cli(monkeypatch)
    monkeypatch.setattr(
        cli,
        "load_merged_config",
        lambda **_: CodespacesConfig(
            connection_owner=ConnectionOwnerConfig(enabled=False),
        ),
    )

    assert runtime_barrier_issue() is not None
    assert cli._cmd_installer_readiness() == 0
    assert json.loads(capsys.readouterr().out)["state"] == "configuration-empty"
