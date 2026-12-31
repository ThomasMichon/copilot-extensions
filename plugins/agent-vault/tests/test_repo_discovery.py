"""Tests for self-contained machine-level repo anchor discovery in agent-vault."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from configuration_context import RepositoryContextRequired
from configuration_layers import ConfigurationError

from agent_vault import (
    cache_targets,
    config,
    configuration,
    configuration_scope,
    repo_discovery,
)
from agent_vault.invocation import use_configuration_root


def _write_registry(
    home: Path,
    repos: dict[str, dict[str, str]],
    *,
    projects: list[str] | None = None,
    srcroot: dict[str, str] | None = None,
) -> None:
    reg_dir = home / ".agent-worktrees"
    reg_dir.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if srcroot:
        lines.append("srcroot:")
        for key, value in srcroot.items():
            lines.append(f"  {key}: {json.dumps(value)}")
    lines.append("repos:")
    for name, entry in repos.items():
        lines.append(f"  {name}:")
        for key, value in entry.items():
            lines.append(f"    {key}: {json.dumps(value)}")
    (reg_dir / "repos.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if projects is not None:
        proj_lines = ["projects:"]
        for name in projects:
            proj_lines.append(f"  {name}: {{}}")
        (reg_dir / "projects.yaml").write_text("\n".join(proj_lines) + "\n", encoding="utf-8")


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    home = tmp_path / "home"
    neutral = tmp_path / "neutral"
    home.mkdir()
    neutral.mkdir()
    native = home / "agent-vault-config.json"
    native.write_text(
        json.dumps(
            {
                "vaults": {
                    "alpha": {"kpdb": str(tmp_path / "alpha.kdbx")},
                    "beta": {"kpdb": str(tmp_path / "beta.kdbx")},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native))
    for key in (
        "AGENT_VAULT",
        "KPDB",
        "VAULT_GROUP",
        "AGENT_VAULT_PORT",
        "AGENT_VAULT_PINNED_CONTEXT",
        "AGENT_CONFIGURATION_CONTEXT",
        "COPILOT_EXTENSIONS_CONTEXT",
        "AGENT_RT_ROOT",
        "AGENT_HOME",
        "AGENT_WORKTREES_HOME",
        "AGENT_VAULT_HOME",
        "AGENT_VAULT_NO_REPO_DISCOVERY",
        "_AGENT_VAULT_FIRST_USE_ROOT",
        "COPILOT_PLUGIN_INSTALL_STAGED",
        "COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, "_ext_config", lambda _cwd: {})
    monkeypatch.setattr(configuration, "_legacy_report", lambda *_args: None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", False)
    monkeypatch.chdir(neutral)
    return home, neutral, native


def test_discovers_single_enabled_repo_anchor_without_session_start_hook(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    home, neutral, _ = isolated_env
    plat = repo_discovery.detect_platform()
    anchor = tmp_path / "anchors" / "knowledge"
    anchor.mkdir(parents=True)
    (anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "group": "Team/Secrets"}),
        encoding="utf-8",
    )
    _write_registry(
        home,
        {"knowledge": {"class": "knowledge", plat: str(anchor)}},
        projects=["knowledge"],
    )

    discovered = repo_discovery.discover_registered_repos(home)
    assert len(discovered) == 1
    assert discovered[0].name == "knowledge"
    assert discovered[0].enabled is True
    assert discovered[0].adopted is True
    assert repo_discovery.discover_enabled_repo_root(home) == anchor.resolve()

    assert configuration.runtime_enabled(str(neutral)) is True
    ctx = config.resolve_context(str(neutral), strict=True)
    assert ctx.vault_name == "alpha"
    assert ctx.group == "Team/Secrets"


def test_application_footprint_vault_discovers_the_suite_registry(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, neutral, _ = isolated_env
    plat = repo_discovery.detect_platform()
    anchor = tmp_path / "anchors" / "knowledge"
    anchor.mkdir(parents=True)
    (anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha"}), encoding="utf-8",
    )
    _write_registry(
        home, {"knowledge": {"class": "knowledge", plat: str(anchor)}}, projects=["knowledge"],
    )
    # The application footprint keeps the Worktrees registry at <suite>/registry.
    suite = home / ".copilot-extensions"
    suite.mkdir()
    os.replace(home / ".agent-worktrees", suite / "registry")
    monkeypatch.setenv("AGENT_VAULT_HOME", str(suite / "apps" / "agent-vault"))

    assert repo_discovery.discover_enabled_repo_root() == anchor.resolve()
    assert configuration.runtime_enabled(str(neutral)) is True

def test_prefers_adopted_repo_and_refuses_ambiguous_enabled_repos(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    home, _, _ = isolated_env
    plat = repo_discovery.detect_platform()
    adopted_anchor = tmp_path / "anchors" / "adopted"
    other_anchor = tmp_path / "anchors" / "other"
    adopted_anchor.mkdir(parents=True)
    other_anchor.mkdir(parents=True)
    (adopted_anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha"}),
        encoding="utf-8",
    )
    (other_anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "beta"}),
        encoding="utf-8",
    )
    _write_registry(
        home,
        {
            "adopted": {"class": "worktree", plat: str(adopted_anchor)},
            "other": {"class": "reference", plat: str(other_anchor)},
        },
        projects=["adopted"],
    )
    assert repo_discovery.discover_enabled_repo_root(home) == adopted_anchor.resolve()

    # When two adopted repos both enable vault, fail closed (do not guess).
    _write_registry(
        home,
        {
            "adopted": {"class": "worktree", plat: str(adopted_anchor)},
            "other": {"class": "worktree", plat: str(other_anchor)},
        },
        projects=["adopted", "other"],
    )
    assert repo_discovery.discover_enabled_repo_root(home) is None


def test_explicit_default_and_caller_repo_precede_registry_discovery(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, neutral, native = isolated_env
    plat = repo_discovery.detect_platform()
    reg_anchor = tmp_path / "anchors" / "reg"
    explicit_root = tmp_path / "anchors" / "explicit"
    caller_repo = tmp_path / "anchors" / "caller"
    for directory in (reg_anchor, explicit_root, caller_repo):
        directory.mkdir(parents=True)
    (reg_anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha"}),
        encoding="utf-8",
    )
    (explicit_root / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "beta"}),
        encoding="utf-8",
    )
    (caller_repo / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "beta", "group": "Caller"}),
        encoding="utf-8",
    )
    _write_registry(home, {"reg": {"class": "knowledge", plat: str(reg_anchor)}})

    # Caller repo beats registry discovery.
    monkeypatch.chdir(caller_repo)
    assert config.resolve_context(strict=True).group == "Caller"

    # Explicit default_configuration_root beats registry discovery from neutral dir.
    monkeypatch.chdir(neutral)
    native.write_text(
        json.dumps(
            {
                "default_configuration_root": str(explicit_root),
                "vaults": {
                    "alpha": {"kpdb": str(tmp_path / "alpha.kdbx")},
                    "beta": {"kpdb": str(tmp_path / "beta.kdbx")},
                },
            }
        ),
        encoding="utf-8",
    )
    assert config.resolve_context(strict=True).vault_name == "beta"


def test_cold_activation_reader_discovers_registered_repo_anchor(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    home, neutral, native = isolated_env
    plat = repo_discovery.detect_platform()
    anchor = tmp_path / "anchors" / "knowledge"
    anchor.mkdir(parents=True)
    (anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "group": "Cold"}),
        encoding="utf-8",
    )
    _write_registry(
        home,
        {"knowledge": {"class": "knowledge", plat: str(anchor)}},
        projects=["knowledge"],
    )
    script = Path(__file__).parents[1] / "scripts" / "runtime-activation.py"
    environment = {
        key: os.environ[key]
        for key in ("SystemRoot", "WINDIR", "COMSPEC", "OS", "PATHEXT")
        if key in os.environ
    }
    environment.update(
        {
            "PATH": "",
            "HOME": str(home),
            "USERPROFILE": str(home),
            "AGENT_VAULT_CONFIG": str(native),
            "AGENT_VAULT_HOME": str(home / "unused-runtime"),
        }
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(script), "--cwd", str(neutral)],
        cwd=neutral,
        env=environment,
        capture_output=True,
        check=False,
        timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert json.loads(result.stdout)["state"] == "configured"


def test_explicit_empty_root_does_not_fall_back_and_resident_preserves_provenance(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, neutral, _ = isolated_env
    plat = repo_discovery.detect_platform()
    anchor = tmp_path / "anchors" / "knowledge"
    empty_root = tmp_path / "empty-root"
    anchor.mkdir(parents=True)
    empty_root.mkdir()
    (anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "group": "FromRegistry"}),
        encoding="utf-8",
    )
    _write_registry(
        home,
        {"knowledge": {"class": "knowledge", plat: str(anchor)}},
        projects=["knowledge"],
    )

    with use_configuration_root(str(empty_root)):
        assert configuration.runtime_enabled() is False
        ctx = config.resolve_context(strict=True)
        assert ctx.vault_name is None
        assert ctx.group is None

    # Resident bound to a neutral snapshot retains discovery provenance and
    # still rejects custody fields added to the discovered anchor later.
    snapshot = configuration.service_configuration_snapshot(str(neutral))
    assert snapshot["root"] == str(neutral)
    config.bind_service_configuration(snapshot["root"])
    assert configuration.runtime_enabled() is True
    assert config.resolve_context(strict=True).group == "FromRegistry"
    (anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "kpdb": "rogue.kdbx"}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="custody"):
        configuration.runtime_enabled()
    with pytest.raises(ConfigurationError, match="custody"):
        config.resolve_context(strict=True)
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)


def test_cache_targets_and_relative_manifest_use_discovered_anchor(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    home, neutral, _ = isolated_env
    plat = repo_discovery.detect_platform()
    anchor = tmp_path / "anchors" / "knowledge"
    anchor.mkdir(parents=True)
    manifest = anchor / "cache-targets.txt"
    manifest.write_text("service/token | password\n", encoding="utf-8")
    (anchor / ".agent-vault.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "vault": "alpha",
                "cache_entries": ["app/api-key"],
                "cache_manifests": ["cache-targets.txt"],
                "cache_maintenance": "selected-service",
            }
        ),
        encoding="utf-8",
    )
    _write_registry(
        home,
        {"knowledge": {"class": "knowledge", plat: str(anchor)}},
        projects=["knowledge"],
    )

    policy = cache_targets.configured(str(neutral))
    assert policy["cache_entries"] == ["app/api-key"]
    assert policy["cache_manifests"] == [str(manifest.resolve())]
    assert policy["cache_maintenance"] == "selected-service"
    assert cache_targets.manifest_path("cache-targets.txt", str(neutral)) == manifest.resolve()


def test_registered_fallback_recovers_when_worktrees_owner_lacks_repo_context(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, neutral, _ = isolated_env
    plat = repo_discovery.detect_platform()
    anchor = tmp_path / "anchors" / "knowledge"
    anchor.mkdir(parents=True)
    (anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "group": "OwnerFallback"}),
        encoding="utf-8",
    )

    def raise_missing(_root: Path, *, native_default: bool = False) -> dict[str, object] | None:
        raise RepositoryContextRequired()

    monkeypatch.setattr(configuration, "owner_report", raise_missing)

    # Without a registered anchor, RepositoryContextRequired still propagates.
    with pytest.raises(RepositoryContextRequired):
        configuration.runtime_enabled(str(neutral))
    with pytest.raises(RepositoryContextRequired):
        config.resolve_context(str(neutral), strict=True)

    # With a registered anchor, discovery supplies activation, context, and cache targets.
    _write_registry(
        home,
        {"knowledge": {"class": "knowledge", plat: str(anchor)}},
        projects=["knowledge"],
    )
    assert configuration.runtime_enabled(str(neutral)) is True
    ctx = config.resolve_context(str(neutral), strict=True)
    assert ctx.vault_name == "alpha"
    assert ctx.group == "OwnerFallback"
    assert cache_targets.configured(str(neutral))["cache_maintenance"] == "local"


def test_ambiguous_adopted_tier_does_not_fall_through_to_knowledge_tier(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    home, _, _ = isolated_env
    plat = repo_discovery.detect_platform()
    a1 = tmp_path / "anchors" / "a1"
    a2 = tmp_path / "anchors" / "a2"
    k3 = tmp_path / "anchors" / "k3"
    for directory in (a1, a2, k3):
        directory.mkdir(parents=True)
        (directory / ".agent-vault.json").write_text(
            json.dumps({"enabled": True, "vault": "alpha"}),
            encoding="utf-8",
        )

    # Case 1: One of the two adopted repos is class=knowledge.
    _write_registry(
        home,
        {
            "a1": {"class": "knowledge", plat: str(a1)},
            "a2": {"class": "worktree", plat: str(a2)},
        },
        projects=["a1", "a2"],
    )
    assert repo_discovery.discover_enabled_repo_root(home) is None

    # Case 2: Two adopted worktree repos + a separate unadopted knowledge repo.
    _write_registry(
        home,
        {
            "a1": {"class": "worktree", plat: str(a1)},
            "a2": {"class": "worktree", plat: str(a2)},
            "k3": {"class": "knowledge", plat: str(k3)},
        },
        projects=["a1", "a2"],
    )
    assert repo_discovery.discover_enabled_repo_root(home) is None


def test_unreadable_or_invalid_candidate_fails_strict_discovery(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    home, _, _ = isolated_env
    plat = repo_discovery.detect_platform()
    good = tmp_path / "anchors" / "good"
    broken = tmp_path / "anchors" / "broken"
    good.mkdir(parents=True)
    broken.mkdir(parents=True)
    (good / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha"}),
        encoding="utf-8",
    )
    (broken / ".agent-vault.json").write_text("{not-json", encoding="utf-8")
    _write_registry(
        home,
        {
            "good": {"class": "knowledge", plat: str(good)},
            "broken": {"class": "worktree", plat: str(broken)},
        },
        projects=["good", "broken"],
    )
    with pytest.raises(ConfigurationError):
        repo_discovery.discover_enabled_repo_root(home)

    # Invalid schema field value (non-string group) also fails strict discovery.
    (broken / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "beta", "group": 42}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="group"):
        repo_discovery.discover_enabled_repo_root(home)


def test_platform_classifier_matches_registry_owner_on_macos_and_containers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert repo_discovery.detect_platform() == "linux"

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        os, "uname", lambda: SimpleNamespace(release="5.15.153.1-microsoft-standard-WSL2"),
        raising=False,
    )
    monkeypatch.setattr(
        repo_discovery,
        "_read_proc",
        lambda path: (
            "100 99 0:50 / / rw - overlay overlay rw\n"
            if path == "/proc/self/mountinfo"
            else ""
        ),
    )
    monkeypatch.setattr(Path, "is_file", lambda self: False)
    assert repo_discovery.detect_platform() == "linux"


def test_machine_default_vault_and_disablement_block_registered_override(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, neutral, native = isolated_env
    plat = repo_discovery.detect_platform()
    anchor = tmp_path / "anchors" / "knowledge"
    anchor.mkdir(parents=True)
    (anchor / "cache-targets.txt").write_text("alpha/token | password\n", encoding="utf-8")
    (anchor / ".agent-vault.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "vault": "alpha",
                "group": "AlphaGroup",
                "cache_entries": ["alpha/key"],
                "cache_manifests": ["cache-targets.txt"],
                "cache_maintenance": "selected-service",
            }
        ),
        encoding="utf-8",
    )
    _write_registry(
        home,
        {"knowledge": {"class": "knowledge", plat: str(anchor)}},
        projects=["knowledge"],
    )

    # Native default_vault=beta blocks importing alpha's vault, cache policy, and manifests.
    native.write_text(
        json.dumps(
            {
                "default_vault": "beta",
                "vaults": {
                    "alpha": {"kpdb": str(tmp_path / "alpha.kdbx")},
                    "beta": {"kpdb": str(tmp_path / "beta.kdbx")},
                },
            }
        ),
        encoding="utf-8",
    )
    assert config.resolve_context(str(neutral), strict=True).vault_name == "beta"
    policy = cache_targets.configured(str(neutral))
    assert policy["cache_entries"] == []
    assert policy["cache_manifests"] == []
    assert policy["cache_maintenance"] == "local"
    assert cache_targets.manifest_path("cache-targets.txt", str(neutral)) == (
        neutral / "cache-targets.txt"
    )

    # Same invariants hold when Worktrees raises RepositoryContextRequired.
    def raise_missing(_root: Path, *, native_default: bool = False) -> dict[str, object] | None:
        raise RepositoryContextRequired()

    monkeypatch.setattr(configuration, "owner_report", raise_missing)
    assert config.resolve_context(str(neutral), strict=True).vault_name == "beta"
    assert cache_targets.configured(str(neutral))["cache_entries"] == []

    # Machine-level enabled: false wins even when Worktrees raises RepositoryContextRequired.
    native.write_text(
        json.dumps(
            {
                "enabled": False,
                "vaults": {
                    "alpha": {"kpdb": str(tmp_path / "alpha.kdbx")},
                },
            }
        ),
        encoding="utf-8",
    )
    assert configuration.runtime_enabled(str(neutral)) is False


def test_service_configuration_snapshot_propagates_discovered_anchor_to_resident(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, neutral, _ = isolated_env
    plat = repo_discovery.detect_platform()
    anchor = tmp_path / "anchors" / "knowledge"
    empty_root = tmp_path / "empty-root"
    anchor.mkdir(parents=True)
    empty_root.mkdir()
    (anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "group": "Resident"}),
        encoding="utf-8",
    )
    _write_registry(
        home,
        {"knowledge": {"class": "knowledge", plat: str(anchor)}},
        projects=["knowledge"],
    )

    # Launcher from neutral dir retains neutral snapshot so resident keeps discovery provenance.
    snapshot = configuration.service_configuration_snapshot(str(neutral))
    assert snapshot["root"] == str(neutral)
    assert "native_default_owner" not in snapshot

    # Resident binding that snapshot activates and resolves the anchor cleanly.
    config.bind_service_configuration(snapshot["root"])
    assert configuration.runtime_enabled() is True
    assert config.resolve_context(strict=True).group == "Resident"
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)

    # Explicit --configuration-root still takes precedence over discovery.
    with use_configuration_root(str(empty_root)):
        assert configuration.service_configuration_root() == str(empty_root)

    # Installed Worktrees raising RepositoryContextRequired also succeeds and retains neutral root.
    def raise_missing(_root: Path, *, native_default: bool = False) -> dict[str, object] | None:
        raise RepositoryContextRequired()

    monkeypatch.setattr(configuration, "owner_report", raise_missing)
    assert configuration.service_configuration_root(str(neutral)) == str(neutral)


def test_service_snapshot_with_native_default_vault_does_not_bind_registered_anchor(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    home, neutral, native = isolated_env
    plat = repo_discovery.detect_platform()
    anchor = tmp_path / "anchors" / "knowledge"
    anchor.mkdir(parents=True)
    (anchor / ".agent-vault.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "vault": "alpha",
                "cache_entries": ["alpha/key"],
            }
        ),
        encoding="utf-8",
    )
    _write_registry(
        home,
        {"knowledge": {"class": "knowledge", plat: str(anchor)}},
        projects=["knowledge"],
    )
    native.write_text(
        json.dumps(
            {
                "enabled": True,
                "default_vault": "beta",
                "vaults": {
                    "alpha": {"kpdb": str(tmp_path / "alpha.kdbx")},
                    "beta": {"kpdb": str(tmp_path / "beta.kdbx")},
                },
            }
        ),
        encoding="utf-8",
    )
    snapshot = configuration.service_configuration_snapshot(str(neutral))
    assert snapshot["root"] == str(neutral)
    config.bind_service_configuration(snapshot["root"])
    assert config.resolve_context(strict=True).vault_name == "beta"
    assert cache_targets.configured()["cache_entries"] == []


def test_mixed_block_and_flow_yaml_repos_and_malformed_projects_yaml(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    home, _, _ = isolated_env
    plat = repo_discovery.detect_platform()
    first = tmp_path / "anchors" / "first"
    second = tmp_path / "anchors" / "second"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    (first / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha"}),
        encoding="utf-8",
    )
    (second / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "beta"}),
        encoding="utf-8",
    )
    reg_dir = home / ".agent-worktrees"
    reg_dir.mkdir(parents=True, exist_ok=True)
    # Mixed block + inline YAML flow mapping must discover both repos and refuse ambiguity.
    (reg_dir / "repos.yaml").write_text(
        "repos:\n"
        "  first:\n"
        "    class: worktree\n"
        f"    {plat}: {json.dumps(str(first))}\n"
        f"  second: {{class: worktree, {plat}: {json.dumps(str(second))}}}\n",
        encoding="utf-8",
    )
    assert len(repo_discovery.discover_registered_repos(home)) == 2
    assert repo_discovery.discover_enabled_repo_root(home) is None

    # Malformed projects.yaml must raise ConfigurationError instead of falling back to knowledge.
    (reg_dir / "repos.yaml").write_text(
        "repos:\n"
        f"  first: {{class: worktree, {plat}: {json.dumps(str(first))}}}\n"
        f"  second: {{class: knowledge, {plat}: {json.dumps(str(second))}}}\n",
        encoding="utf-8",
    )
    (reg_dir / "projects.yaml").write_text("projects: {unterminated\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="projects.yaml"):
        repo_discovery.discover_enabled_repo_root(home)


def test_yaml_anchors_and_non_portable_fields_are_rejected_and_agent_home_honored(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, neutral, _ = isolated_env
    plat = repo_discovery.detect_platform()
    anchor = tmp_path / "anchors" / "relocated"
    anchor.mkdir(parents=True)
    (anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "group": "Relocated"}),
        encoding="utf-8",
    )

    # AGENT_HOME relocates the legacy ~/.agent-worktrees registry directory.
    relocated_home = tmp_path / "agent-home"
    relocated_home.mkdir()
    _write_registry(
        relocated_home,
        {"relocated": {"class": "knowledge", plat: str(anchor)}},
        projects=["relocated"],
    )
    monkeypatch.setenv("AGENT_HOME", str(relocated_home))
    assert repo_discovery.discover_enabled_repo_root() == anchor.resolve()
    assert config.resolve_context(str(neutral), strict=True).group == "Relocated"
    monkeypatch.delenv("AGENT_HOME")

    # Unsupported YAML anchors/aliases are rejected explicitly, never silently skipped.
    reg_dir = home / ".agent-worktrees"
    reg_dir.mkdir(parents=True, exist_ok=True)
    (reg_dir / "repos.yaml").write_text(
        "repos:\n"
        "  alpha: &alpha\n"
        "    class: worktree\n"
        f"    {plat}: {json.dumps(str(anchor))}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="anchor"):
        repo_discovery.discover_enabled_repo_root(home)

    # Non-portable custody fields (e.g. kpdb/port) in a discovered anchor are rejected.
    (reg_dir / "repos.yaml").write_text(
        "repos:\n"
        f"  alpha: {{class: knowledge, {plat}: {json.dumps(str(anchor))}}}\n",
        encoding="utf-8",
    )
    (anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "kpdb": "override.kdbx"}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="custody"):
        repo_discovery.discover_enabled_repo_root(home)


def test_client_and_resident_agree_when_owner_layers_override_discovered_anchor(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, neutral, _ = isolated_env
    plat = repo_discovery.detect_platform()
    anchor = tmp_path / "anchors" / "base"
    machine_layer = tmp_path / "anchors" / "repo-machine"
    anchor.mkdir(parents=True)
    machine_layer.mkdir(parents=True)
    (anchor / ".agent-vault.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "vault": "alpha",
                "group": "BaseGroup",
                "cache_entries": ["base/entry"],
            }
        ),
        encoding="utf-8",
    )
    (machine_layer / ".agent-vault.json").write_text(
        json.dumps({"enabled": False, "vault": "beta", "group": "MachineGroup"}),
        encoding="utf-8",
    )
    _write_registry(
        home,
        {"base": {"class": "knowledge", plat: str(anchor)}},
        projects=["base"],
    )

    def owner_for_root(root: Path, *, native_default: bool = False) -> dict[str, object] | None:
        if root.resolve() == anchor.resolve():
            return {
                "schema": "agent-worktrees.configuration",
                "version": 1,
                "context": {
                    "repository_id": "base",
                    "execution_machine": "fixture",
                    "installation_cell": "legacy",
                    "binding": "unbound",
                    "base_root": str(anchor),
                },
                "repository_machine_root": str(machine_layer),
            }
        raise RepositoryContextRequired()

    monkeypatch.setattr(configuration, "owner_report", owner_for_root)

    # Client activation, context resolution, and resident bound to snapshot all agree.
    assert configuration.runtime_enabled(str(neutral)) is False
    client_ctx = config.resolve_context(str(neutral), strict=True)
    assert client_ctx.vault_name == "beta"
    assert client_ctx.group == "MachineGroup"

    snapshot = configuration.service_configuration_snapshot(str(neutral))
    config.bind_service_configuration(snapshot["root"])
    assert configuration.runtime_enabled() is False
    resident_ctx = config.resolve_context(strict=True)
    assert resident_ctx.vault_name == client_ctx.vault_name
    assert resident_ctx.group == client_ctx.group


def test_native_kpdb_and_default_vault_activation_and_yaml_headers_and_cell_discovery(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, neutral, native = isolated_env
    plat = repo_discovery.detect_platform()
    anchor = tmp_path / "anchors" / "alpha"
    anchor.mkdir(parents=True)
    (anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "group": "Alpha"}),
        encoding="utf-8",
    )

    # 1. YAML document header `---` is accepted; multi-document streams are rejected.
    reg_dir = home / ".agent-worktrees"
    reg_dir.mkdir(parents=True, exist_ok=True)
    (reg_dir / "repos.yaml").write_text(
        "---\nrepos:\n"
        f"  alpha: {{class: knowledge, {plat}: {json.dumps(str(anchor))}}}\n...\n",
        encoding="utf-8",
    )
    assert repo_discovery.discover_enabled_repo_root(home) == anchor.resolve()

    (reg_dir / "repos.yaml").write_text(
        "---\nrepos:\n  alpha: {}\n---\nrepos: {}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="multi-document"):
        repo_discovery.discover_enabled_repo_root(home)

    # Restore valid registry for remaining checks.
    _write_registry(
        home,
        {"alpha": {"class": "knowledge", plat: str(anchor)}},
        projects=["alpha"],
    )

    # 2. Native kpdb with multiple named vaults blocks registered override (even with RepositoryContextRequired).
    native_db = tmp_path / "native-flat.kdbx"
    native.write_text(
        json.dumps(
            {
                "kpdb": str(native_db),
                "vaults": {
                    "alpha": {"kpdb": str(tmp_path / "alpha.kdbx")},
                    "beta": {"kpdb": str(tmp_path / "beta.kdbx")},
                },
            }
        ),
        encoding="utf-8",
    )
    assert config.resolve_context(str(neutral), strict=True).kpdb == str(native_db)

    def raise_missing(_root: Path, *, native_default: bool = False) -> dict[str, object] | None:
        raise RepositoryContextRequired()

    monkeypatch.setattr(configuration, "owner_report", raise_missing)
    assert config.resolve_context(str(neutral), strict=True).kpdb == str(native_db)
    assert cache_targets.configured(str(neutral))["cache_entries"] == []

    # 3. Native default_vault without machine `enabled` keeps activation consistent with resident binding.
    monkeypatch.setattr(configuration, "owner_report", lambda *_a, **_k: None)
    native.write_text(
        json.dumps(
            {
                "default_vault": "beta",
                "vaults": {
                    "alpha": {"kpdb": str(tmp_path / "alpha.kdbx")},
                    "beta": {"kpdb": str(tmp_path / "beta.kdbx")},
                },
            }
        ),
        encoding="utf-8",
    )
    assert configuration.runtime_enabled(str(neutral)) is False
    snapshot = configuration.service_configuration_snapshot(str(neutral))
    assert snapshot["root"] == str(neutral)

    # 4. AGENT_HOME relocates registry while keeping `~/` path expansion tied to user home.
    user_repo = home / "src" / "tilde-repo"
    user_repo.mkdir(parents=True)
    (user_repo / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha"}),
        encoding="utf-8",
    )
    relocated_agent_home = tmp_path / "relocated-registry-home"
    relocated_agent_home.mkdir()
    _write_registry(
        relocated_agent_home,
        {"tilde": {"class": "knowledge", plat: "~/src/tilde-repo"}},
    )
    monkeypatch.setenv("AGENT_HOME", str(relocated_agent_home))
    assert repo_discovery.discover_enabled_repo_root() == user_repo.resolve()
    monkeypatch.delenv("AGENT_HOME")

    # 5. Namespaced installation cell reads only its validated cell's agent-worktrees registry.
    cell_root = tmp_path / "durable" / "marketplaces" / "demo--1234"
    cell_vault = cell_root / "plugins" / "agent-vault"
    cell_wt = cell_root / "plugins" / "agent-worktrees"
    cell_anchor = tmp_path / "anchors" / "cell-repo"
    for directory in (cell_vault, cell_wt, cell_anchor):
        directory.mkdir(parents=True)
    (cell_anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "beta"}),
        encoding="utf-8",
    )
    (cell_wt / "repos.yaml").write_text(
        f"repos:\n  cell-repo: {{class: knowledge, {plat}: {json.dumps(str(cell_anchor))}}}\n",
        encoding="utf-8",
    )
    context_file = cell_vault / "install.json"
    context_file.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(context_file))
    monkeypatch.setenv("AGENT_RT_ROOT", str(cell_vault))
    from agent_vault import _peer_launch

    monkeypatch.setattr(
        _peer_launch,
        "validate_owner",
        lambda _plugin, _own_root, _raw: {
            "cellRoot": str(cell_root),
            "pluginRoot": str(cell_vault),
        },
    )
    assert repo_discovery.discover_enabled_repo_root() == cell_anchor.resolve()


def test_duplicate_keys_tolerant_fail_closed_and_port_only_extension(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, neutral, _ = isolated_env
    plat = repo_discovery.detect_platform()
    a1 = tmp_path / "anchors" / "a1"
    a2 = tmp_path / "anchors" / "a2"
    a1.mkdir(parents=True)
    a2.mkdir(parents=True)
    (a1 / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "group": "Alpha"}),
        encoding="utf-8",
    )
    (a2 / ".agent-vault.json").write_text("{not-json", encoding="utf-8")

    # 1. Tolerant mode (strict=False) returns None instead of skipping broken candidate and selecting alpha.
    _write_registry(
        home,
        {
            "a1": {"class": "knowledge", plat: str(a1)},
            "a2": {"class": "worktree", plat: str(a2)},
        },
        projects=["a1", "a2"],
    )
    assert repo_discovery.discover_enabled_repo(home, strict=False) is None
    assert config.resolve_context(str(neutral), strict=False).vault_name is None

    # 2. Duplicate mapping keys are rejected in block YAML, flow YAML, and JSON.
    reg_dir = home / ".agent-worktrees"
    (reg_dir / "repos.yaml").write_text(
        "repos:\n"
        f"  dup: {{class: worktree, {plat}: {json.dumps(str(a1))}}}\n"
        f"  dup: {{class: worktree, {plat}: {json.dumps(str(a2))}}}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="duplicate"):
        repo_discovery.discover_enabled_repo_root(home)

    (reg_dir / "repos.yaml").write_text(
        '{"repos":{"dup":{},"dup":{}}}\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="duplicate"):
        repo_discovery.discover_enabled_repo_root(home)

    # 3. Port-only extension config does NOT suppress registered-repo discovery.
    _write_registry(
        home,
        {"a1": {"class": "knowledge", plat: str(a1)}},
        projects=["a1"],
    )
    monkeypatch.setattr(config, "_ext_config", lambda _cwd: {"port": 20001})
    resolved = config.resolve_context(str(neutral), strict=True)
    assert resolved.vault_name == "alpha"
    assert resolved.port == 20001


def test_wrapped_multiline_yaml_path_list_projects_and_resident_owner_refusal(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, neutral, _ = isolated_env
    plat = repo_discovery.detect_platform()
    long_anchor = tmp_path / "very long directory name with spaces" / "nested anchor root" / "repo"
    long_anchor.mkdir(parents=True)
    (long_anchor / ".agent-vault.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "vault": "alpha",
                "group": "Wrapped",
                "cache_entries": ["wrapped/key"],
            }
        ),
        encoding="utf-8",
    )
    reg_dir = home / ".agent-worktrees"
    reg_dir.mkdir(parents=True, exist_ok=True)
    # 1. Multiline wrapped path scalar as produced by yaml.safe_dump.
    parts = str(long_anchor).split(" ", 1)
    assert len(parts) == 2
    (reg_dir / "repos.yaml").write_text(
        "repos:\n"
        "  wrapped:\n"
        "    class: knowledge\n"
        f"    {plat}: {parts[0]}\n"
        f"      {parts[1]}\n",
        encoding="utf-8",
    )
    assert repo_discovery.discover_enabled_repo_root(home) == long_anchor.resolve()

    # 2. List-valued `projects:` in projects.yaml is rejected in strict mode and fails closed in tolerant mode.
    (reg_dir / "projects.yaml").write_text("projects: [first, second]\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="projects"):
        repo_discovery.discover_enabled_repo_root(home)
    assert repo_discovery.discover_enabled_repo(home, strict=False) is None
    (reg_dir / "projects.yaml").unlink()

    # 3. Discovery -> snapshot -> resident bind succeeds even when owner_report refuses both dirs.
    def refuse_all(_root: Path, *, native_default: bool = False) -> dict[str, object] | None:
        raise RepositoryContextRequired()

    monkeypatch.setattr(configuration, "owner_report", refuse_all)
    snapshot = configuration.service_configuration_snapshot(str(neutral))
    assert snapshot["root"] == str(neutral)
    config.bind_service_configuration(snapshot["root"])
    assert configuration.runtime_enabled() is True
    assert config.resolve_context(strict=True).group == "Wrapped"
    assert cache_targets.configured()["cache_entries"] == ["wrapped/key"]


def test_block_sequence_null_projects_machine_enabled_and_extension_agreement(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, neutral, native = isolated_env
    plat = repo_discovery.detect_platform()
    anchor = tmp_path / "anchors" / "base"
    machine_layer = tmp_path / "anchors" / "repo-machine"
    anchor.mkdir(parents=True)
    machine_layer.mkdir(parents=True)
    (anchor / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "group": "Alpha"}),
        encoding="utf-8",
    )
    (machine_layer / ".agent-vault.json").write_text(
        json.dumps({"enabled": False}),
        encoding="utf-8",
    )
    reg_dir = home / ".agent-worktrees"
    reg_dir.mkdir(parents=True, exist_ok=True)
    (reg_dir / "repos.yaml").write_text(
        "repos:\n"
        f"  base: {{class: knowledge, {plat}: {json.dumps(str(anchor))}}}\n",
        encoding="utf-8",
    )

    # 1. Block-sequence projects.yaml is rejected in strict mode and returns None in tolerant mode.
    (reg_dir / "projects.yaml").write_text(
        "projects:\n  - first\n  - second\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="projects"):
        repo_discovery.discover_enabled_repo_root(home)
    assert repo_discovery.discover_enabled_repo(home, strict=False) is None

    # 2. Unquoted YAML null / ~ is accepted as empty projects; quoted "null" is rejected.
    for valid_null in ("projects: null\n", "projects: ~\n", "projects: NULL\n"):
        (reg_dir / "projects.yaml").write_text(valid_null, encoding="utf-8")
        assert repo_discovery.discover_enabled_repo_root(home) == anchor.resolve()
    (reg_dir / "projects.yaml").write_text('projects: "null"\n', encoding="utf-8")
    with pytest.raises(ConfigurationError, match="projects"):
        repo_discovery.discover_enabled_repo_root(home)
    (reg_dir / "projects.yaml").unlink()

    # 3. Native machine enabled: true must still compose discovered anchor's repo-machine enabled: false.
    native.write_text(
        json.dumps(
            {
                "enabled": True,
                "vaults": {
                    "alpha": {"kpdb": str(tmp_path / "alpha.kdbx")},
                    "beta": {"kpdb": str(tmp_path / "beta.kdbx")},
                },
            }
        ),
        encoding="utf-8",
    )

    def owner_report_stub(
        root: Path, *, native_default: bool = False
    ) -> dict[str, object] | None:
        if root.resolve() == anchor.resolve():
            return {
                "schema": "agent-worktrees.configuration",
                "version": 1,
                "context": {
                    "repository_id": "base",
                    "execution_machine": "fixture",
                    "installation_cell": "legacy",
                    "binding": "unbound",
                    "base_root": str(anchor),
                },
                "repository_machine_root": str(machine_layer),
            }
        return None

    monkeypatch.setattr(configuration, "owner_report", owner_report_stub)
    assert configuration.runtime_enabled(str(neutral)) is False

    def owner_report_raising(
        root: Path, *, native_default: bool = False
    ) -> dict[str, object] | None:
        if root.resolve() == anchor.resolve():
            return owner_report_stub(root, native_default=native_default)
        raise RepositoryContextRequired()

    monkeypatch.setattr(configuration, "owner_report", owner_report_raising)
    assert configuration.runtime_enabled(str(neutral)) is False

    # 4. Extension selecting vault B agrees with cold runtime_enabled() when anchor opts into vault A.
    monkeypatch.setattr(configuration, "owner_report", lambda *_a, **_k: None)
    native.write_text(
        json.dumps(
            {
                "vaults": {
                    "alpha": {"kpdb": str(tmp_path / "alpha.kdbx")},
                    "beta": {"kpdb": str(tmp_path / "beta.kdbx")},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "_ext_config", lambda _cwd: {"vault": "beta"})
    assert configuration.runtime_enabled(str(neutral)) is True
    snapshot = configuration.service_configuration_snapshot(str(neutral))
    assert snapshot["root"] == str(neutral)
    config.bind_service_configuration(snapshot["root"])
    assert configuration.runtime_enabled() is True
    assert config.resolve_context(strict=True).vault_name == "alpha"
