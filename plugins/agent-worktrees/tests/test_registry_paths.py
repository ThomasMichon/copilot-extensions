"""Installation-context selection for config/projects/repos registry paths."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest
import yaml
from plugin_activation import ActivationReport

from agent_worktrees import (
    __main__ as m,
    activity,
    config,
    config_migrations,
    doctor,
    installer,
    output,
    project_state,
    registry_paths,
    repos,
)
from agent_worktrees.picker_support import pivots
from agent_worktrees.project_adoption import prepare_namespaced_project_state

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CONTEXT_HELPER = (
    PLUGIN_ROOT / "scripts" / "installation-context" / "installation_context.py"
)
REGISTRY_HELPER = PLUGIN_ROOT / "scripts" / "registry_root.py"

def _context() -> dict[str, Any]:
    result = registry_paths.installation_context()
    assert result is not None
    return result


def _load_script(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _payload(tmp_path: Path, label: str, plugin: str = "agent-worktrees") -> Path:
    root = tmp_path / label
    helper_dir = root / "scripts" / "installation-context"
    helper_dir.mkdir(parents=True)
    for source in CONTEXT_HELPER.parent.glob("*.py"):
        shutil.copyfile(source, helper_dir / source.name)
    shutil.copyfile(REGISTRY_HELPER, root / "scripts" / "registry_root.py")
    (root / "plugin.json").write_text(
        json.dumps({"name": plugin, "version": "0.0.1-dev1"}),
        encoding="utf-8",
    )
    return root


def _stamp(
    durable: Path,
    payload: Path,
    *,
    marketplace: str,
    repository: str,
    plugin: str = "agent-worktrees",
    source: dict[str, Any] | None = None,
) -> tuple[Path, Path]:
    # Scrub ambient installation-context env this test process may have
    # inherited from a live Copilot CLI session it is itself running inside
    # (COPILOT_PLUGIN_ROOT et al.) -- an explicit --payload-root must win, not
    # conflict with a stray inherited pointer to the *real* installed plugin.
    stamp_env = {**os.environ}
    for stray in ("COPILOT_PLUGIN_ROOT", "COPILOT_EXTENSIONS_CONTEXT",
                  "AGENT_WORKTREES_PAYLOAD_ROOT"):
        stamp_env.pop(stray, None)
    completed = subprocess.run(
        [
            sys.executable,
            str(payload / "scripts" / "installation-context" / "installation_context.py"),
            "stamp",
            "--source-json",
            json.dumps(source if source is not None else {"source": "github", "repo": repository}),
            "--marketplace-key",
            marketplace,
            "--plugin-id",
            plugin,
            "--payload-root",
            str(payload),
            "--payload-version",
            "0.0.1-dev1",
            "--payload-origin",
            "explicit",
            "--expected-namespace-generation",
            "0",
            "--expected-install-generation",
            "0",
            "--durable-home",
            str(durable),
        ],
        capture_output=True,
        text=True,
        check=False,
        env=stamp_env,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    result = json.loads(completed.stdout)
    return Path(result["installReceipt"]), Path(result["pluginRoot"])


def _select(monkeypatch: pytest.MonkeyPatch, context: Path, payload: Path) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(context))
    monkeypatch.setenv("AGENT_WORKTREES_PAYLOAD_ROOT", str(payload))
    monkeypatch.delenv("COPILOT_PLUGIN_ROOT", raising=False)


def _register_repo(name: str, remote: str) -> None:
    registry = repos.read_registry()
    registry.repos[name] = repos.RepoEntry(
        name=name, repo_class="worktree", remote=remote,
    )
    repos.write_registry(registry)


def test_registry_paths_standalone_import_needs_no_package_or_site_dependencies(tmp_path: Path) -> None:
    home = tmp_path / "synthetic-home"
    program = """
import importlib.util
import sys

assert sys.flags.isolated and sys.flags.no_site
assert "site" not in sys.modules and "agent_worktrees" not in sys.modules
spec = importlib.util.spec_from_file_location("standalone_registry_paths", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
assert module.__package__ == "" and "agent_worktrees" not in sys.modules
print(module._legacy_root())
"""
    completed = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", program,
         str(PLUGIN_ROOT / "src" / "agent_worktrees" / "registry_paths.py")],
        cwd=tmp_path, env={**os.environ, "AGENT_HOME": str(home)},
        capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == str(home / ".agent-worktrees") + "\n"
    assert completed.stderr == ""


def test_legacy_paths_remain_exact_and_ignore_runtime_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.setenv("AGENT_RT_ROOT", str(tmp_path / "spoofed-runtime"))

    expected = Path.home() / ".agent-worktrees"
    assert config.global_config_path() == expected / "config.yaml"
    assert installer.projects_yaml_path() == expected / "projects.yaml"
    assert repos._repos_yaml_path() == expected / "repos.yaml"
    assert config.project_dir("example") == Path.home() / ".example"


@pytest.mark.parametrize("manifest", [
    {"service": "another-plugin", "source": {"path": "."}},
    {"service": "agent-worktrees", "source": {"path": "."}},
    {"service": "agent-worktrees", "source": []},
])
def test_relocated_payload_discovery_refuses_invalid_deployment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, manifest: dict[str, Any]) -> None:
    runtime = tmp_path / ".agent-worktrees"
    runtime.mkdir()
    (runtime / "deploy-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    for key in ("COPILOT_EXTENSIONS_CONTEXT", "AGENT_WORKTREES_PAYLOAD_ROOT", "COPILOT_PLUGIN_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        registry_paths, "__file__", str(tmp_path / "Lib" / "site-packages" / "agent_worktrees" / "registry_paths.py"),
    )

    with pytest.raises(ValueError, match="deploy"):
        registry_paths._payload_root()


def test_explicit_context_does_not_consult_legacy_payload_deployment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runtime = tmp_path / ".agent-worktrees"
    runtime.mkdir()
    (runtime / "deploy-manifest.json").write_text("invalid", encoding="utf-8")
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "")
    for key in ("AGENT_WORKTREES_PAYLOAD_ROOT", "COPILOT_PLUGIN_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        registry_paths, "__file__", str(tmp_path / "Lib" / "site-packages" / "agent_worktrees" / "registry_paths.py"),
    )

    assert registry_paths._payload_root() == tmp_path / "Lib"


def test_explicit_context_selects_all_three_registry_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolated_home = tmp_path / "sandbox"
    monkeypatch.setenv("AGENT_HOME", str(isolated_home))
    payload = _payload(tmp_path, "payload")
    context, plugin_root = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="example-primary",
        repository="Example-Org/Example-Marketplace",
    )
    _select(monkeypatch, context, payload)

    assert config.global_config_path() == plugin_root / "config.yaml"
    assert config.install_dir() == plugin_root
    from agent_worktrees import identity_vault_settings
    assert identity_vault_settings.settings_path() == plugin_root / "identity-vault.json"
    assert activity.log_path() == plugin_root / "logs" / "activity.jsonl"
    assert installer.projects_yaml_path() == plugin_root / "projects.yaml"
    assert repos._repos_yaml_path() == plugin_root / "repos.yaml"
    assert doctor._projects_path() == plugin_root / "projects.yaml"
    assert installer._receipt_path("example").is_relative_to(
        config.legacy_install_dir()
    )
    owner = installer._binstub_owner()
    resolved_context = _context()
    assert owner["marketplace_id"] == resolved_context["marketplaceId"]
    assert owner["install_receipt"] == resolved_context["installReceipt"]
    _register_repo("example", "https://github.com/example/repo.git")
    assert (plugin_root / "repos.yaml").is_file()
    assert not (isolated_home / ".agent-worktrees" / "repos.yaml").exists()
    installer.write_projects_registry({"projects": {"example": {}}})
    assert repos._adopted_project_names() == {"example"}


@pytest.mark.parametrize("nested", [False, True])
def test_installed_registry_validation_never_executes_live_payload_code(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, nested: bool) -> None:
    payload = _payload(tmp_path, "payload")
    context, plugin_root = _stamp(
        tmp_path / "durable", payload,
        marketplace="pinned", repository="Example-Org/Pinned-Marketplace",
    )
    _select(monkeypatch, context, payload)
    prefix = tmp_path / "installed"
    bootstrap = prefix / ".runtime-bootstrap"
    shutil.copytree(payload / "scripts", bootstrap)
    monkeypatch.setattr(sys, "prefix", str(prefix / ".venv" if nested else prefix))
    (payload / "scripts" / "registry_root.py").write_text(
        'raise AssertionError("executed mutable registry helper")\n', encoding="utf-8",
    )
    (payload / "scripts" / "installation-context" / "installation_context.py").write_text(
        'raise AssertionError("executed mutable context validator")\n', encoding="utf-8",
    )
    assert config.install_dir() == plugin_root
    assert _context()["pluginRoot"] == str(plugin_root)


def test_wheel_registry_helper_does_not_fall_back_to_mutable_payload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    package = tmp_path / "installed-package"
    scripts = package / "_runtime_assets" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "registry_root.py").write_text("OWNER = 'wheel'\n", encoding="utf-8")
    payload = _payload(tmp_path, "payload")
    (payload / "scripts" / "registry_root.py").write_text(
        'raise AssertionError("mutable payload executed")\n', encoding="utf-8",
    )
    monkeypatch.setattr(registry_paths, "__file__", str(package / "registry_paths.py"))
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "environment"))
    monkeypatch.setenv("AGENT_WORKTREES_PAYLOAD_ROOT", str(payload))
    assert registry_paths._helper().OWNER == "wheel"


def test_wheel_resident_hook_client_uses_packaged_policy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    package = tmp_path / "installed-package"
    scripts = package / "_runtime_assets" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "hook_client.py").write_text("OWNER = 'wheel'\n", encoding="utf-8")
    data = tmp_path / "data"
    (data / "bin").mkdir(parents=True)
    (data / "bin" / "hook_client.py").write_text(
        'raise AssertionError("mutable policy executed")\n', encoding="utf-8",
    )
    monkeypatch.setattr(m, "__file__", str(package / "__main__.py"))
    monkeypatch.setattr(config, "install_dir", lambda: data)
    client = m._load_hook_client_module()
    assert client is not None and client.OWNER == "wheel"


def test_incomplete_installed_registry_bootstrap_cannot_fall_back_to_payload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    payload = _payload(tmp_path, "payload")
    prefix = tmp_path / "installed"
    (prefix / ".runtime-bootstrap").mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setenv("AGENT_WORKTREES_PAYLOAD_ROOT", str(payload))
    with pytest.raises(ValueError, match="helper is unavailable"):
        registry_paths._helper()


def test_registry_validator_reuses_code_but_revalidates_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    payload = _payload(tmp_path, "payload")
    context, plugin_root = _stamp(
        tmp_path / "durable", payload,
        marketplace="cached", repository="Example-Org/Cached-Validator",
    )
    _select(monkeypatch, context, payload)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "uninstalled"))

    assert config.install_dir() == plugin_root
    first = sys.modules["_agent_worktrees_registry_installation_context"]
    original_code = dict(first._registry_compiled_sources)
    assert _context()["pluginRoot"] == str(plugin_root)
    second = sys.modules["_agent_worktrees_registry_installation_context"]
    assert second is not first
    assert original_code
    assert all(second._registry_compiled_sources[name][2] is entry[2]
               for name, entry in original_code.items())

    context.write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        config.install_dir()


@pytest.mark.parametrize("changed_file", [
    "installation_context.py", "_installation_context_base.py",
])
def test_registry_validator_reloads_changed_code_with_same_stat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, changed_file: str,
) -> None:
    payload = _payload(tmp_path, "payload")
    context, plugin_root = _stamp(
        tmp_path / "durable", payload,
        marketplace="changed", repository="Example-Org/Changed-Validator",
    )
    _select(monkeypatch, context, payload)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "uninstalled"))
    source = payload / "scripts" / "installation-context" / changed_file
    source.write_text(source.read_text(encoding="utf-8") + "\nCACHE_PROBE = 'before'\n",
                      encoding="utf-8")
    assert config.install_dir() == plugin_root
    first = sys.modules["_agent_worktrees_registry_installation_context"]
    assert first.CACHE_PROBE == "before"
    original_stat = source.stat()
    source.write_text(source.read_text(encoding="utf-8").replace(
        "CACHE_PROBE = 'before'", "CACHE_PROBE = 'after!'",
    ), encoding="utf-8")
    os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    assert source.stat().st_size == original_stat.st_size

    assert config.install_dir() == plugin_root
    second = sys.modules["_agent_worktrees_registry_installation_context"]
    assert second is not first
    assert second.CACHE_PROBE == "after!"


def test_registry_validator_does_not_retain_interleaved_fragment_code(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    payload = _payload(tmp_path, "payload")
    context, plugin_root = _stamp(
        tmp_path / "durable", payload,
        marketplace="interleaved", repository="Example-Org/Interleaved-Validator",
    )
    _select(monkeypatch, context, payload)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "uninstalled"))
    fragment = payload / "scripts" / "installation-context" / "_installation_context_base.py"
    original = fragment.read_text(encoding="utf-8") + "\nCACHE_PROBE = 'original'\n"
    fragment.write_text(original, encoding="utf-8")
    read_text = Path.read_text
    target = fragment.resolve()
    read_paths = {target}
    if os.name == "nt":
        # The loader may use an extended path to the same fixture.
        spelling = str(target)
        if not spelling.startswith("\\\\?\\"):
            native = "\\\\?\\UNC\\" + spelling[2:] if spelling.startswith("\\\\") else "\\\\?\\" + spelling
            read_paths.add(Path(native))

    def interleaved_read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path in read_paths:
            target.write_text(original.replace("'original'", "'interleaved'"), encoding="utf-8")
            try:
                return read_text(path, *args, **kwargs)
            finally:
                target.write_text(original, encoding="utf-8")
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", interleaved_read)
        assert config.install_dir() == plugin_root
        first = sys.modules["_agent_worktrees_registry_installation_context"]
        assert first.CACHE_PROBE == "interleaved"

    assert config.install_dir() == plugin_root
    second = sys.modules["_agent_worktrees_registry_installation_context"]
    assert second is not first
    assert second.CACHE_PROBE == "original"


def test_binstub_arbitration_is_shared_across_validated_cells(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolated_home = tmp_path / "sandbox"
    monkeypatch.setenv("AGENT_HOME", str(isolated_home))
    ledger = isolated_home / ".agent-worktrees" / "binstub-receipts"
    first_receipt = None
    for label in ("first", "second"):
        payload = _payload(tmp_path, label)
        context, plugin_root = _stamp(
            tmp_path / "durable",
            payload,
            marketplace=label,
            repository=f"Example-Org/{label}-Marketplace",
        )
        _select(monkeypatch, context, payload)
        _register_repo("example", "https://github.com/example/repo.git")
        assert installer.local_bin() == isolated_home / ".local" / "bin"
        with installer._binstub_lock("__registries__"):
            assert (ledger / ".__registries__.lock").is_file()
            assert not (plugin_root / "binstub-receipts").exists()
        if first_receipt is None:
            installer._deploy_project_binstub("example")
            first_receipt = (ledger / "example.json").read_bytes()
        else:
            with pytest.raises(installer.BinstubOwnershipError, match="ownership transfer"):
                installer._deploy_project_binstub("example")
            assert (ledger / "example.json").read_bytes() == first_receipt
    assert not (Path.home() / ".agent-worktrees" / "binstub-receipts").exists()


def test_two_cells_do_not_share_registry_writes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    first_payload = _payload(tmp_path, "first-payload")
    second_payload = _payload(tmp_path, "second-payload")
    first_context, first_root = _stamp(
        tmp_path / "durable",
        first_payload,
        marketplace="first",
        repository="Example-Org/First-Marketplace",
    )
    second_context, second_root = _stamp(
        tmp_path / "durable",
        second_payload,
        marketplace="second",
        repository="Example-Org/Second-Marketplace",
    )

    _select(monkeypatch, first_context, first_payload)
    installer.write_projects_registry({"projects": {"first": {}}})
    repos.write_registry(
        repos.ReposRegistry(repos={"first": repos.RepoEntry(name="first")})
    )

    _select(monkeypatch, second_context, second_payload)
    installer.write_projects_registry({"projects": {"second": {}}})
    repos.write_registry(
        repos.ReposRegistry(repos={"second": repos.RepoEntry(name="second")})
    )

    first_projects = yaml.safe_load(
        (first_root / "projects.yaml").read_text(encoding="utf-8")
    )
    second_projects = yaml.safe_load(
        (second_root / "projects.yaml").read_text(encoding="utf-8")
    )
    assert set(first_projects["projects"]) == {"first"}
    assert set(second_projects["projects"]) == {"second"}
    first_repos = (first_root / "repos.yaml").read_text(encoding="utf-8")
    assert "first:" in first_repos
    assert "second:" not in first_repos


def test_invalid_context_refuses_legacy_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolated_home = tmp_path / "sandbox"
    monkeypatch.setenv("AGENT_HOME", str(isolated_home))
    payload = _payload(tmp_path, "payload")
    invalid = tmp_path / "invalid" / "install.json"
    invalid.parent.mkdir()
    invalid.write_text("{", encoding="utf-8")
    legacy = Path.home() / ".agent-worktrees"
    (legacy / "projects.yaml").write_text(
        "projects:\n  legacy: {}\n", encoding="utf-8"
    )
    _select(monkeypatch, invalid, payload)

    with pytest.raises(ValueError):
        installer.read_projects_registry()
    with pytest.raises(ValueError):
        repos.write_registry(repos.ReposRegistry())
    assert not (isolated_home / ".agent-worktrees" / "repos.yaml").exists()


def test_missing_registry_helper_has_bounded_validation_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="missing-helper",
        repository="Example-Org/Missing-Helper-Marketplace",
    )
    (payload / "scripts" / "registry_root.py").unlink()
    _select(monkeypatch, context, payload)

    with pytest.raises(ValueError, match="registry-root helper is unavailable"):
        config.global_config_path()


def test_context_rejects_foreign_plugin_and_payload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    aw_payload = _payload(tmp_path, "aw-payload")
    other_payload = _payload(tmp_path, "other-payload", plugin="agent-bridge")
    foreign_context, _ = _stamp(
        tmp_path / "foreign-durable",
        other_payload,
        marketplace="foreign",
        repository="Example-Org/Foreign-Marketplace",
        plugin="agent-bridge",
    )
    _select(monkeypatch, foreign_context, aw_payload)
    with pytest.raises(ValueError):
        repos.read_registry()

    real_context, _ = _stamp(
        tmp_path / "real-durable",
        aw_payload,
        marketplace="real",
        repository="Example-Org/Real-Marketplace",
    )
    spoof_payload = _payload(tmp_path, "spoof-payload")
    _select(monkeypatch, real_context, spoof_payload)
    with pytest.raises(ValueError):
        config.global_config_path()


def test_eager_migration_only_mutates_selected_registry_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    payload = _payload(tmp_path, "payload")
    context, plugin_root = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="migration",
        repository="Example-Org/Migration-Marketplace",
    )
    legacy = Path.home() / ".agent-worktrees" / "projects.yaml"
    legacy.write_text(
        "schema_version: 1\nprojects:\n  legacy:\n    anchor: /legacy\n",
        encoding="utf-8",
    )
    selected = plugin_root / "projects.yaml"
    selected.write_text(
        "schema_version: 1\nprojects:\n  selected:\n    anchor: /selected\n",
        encoding="utf-8",
    )
    _select(monkeypatch, context, payload)

    config_migrations.run_migrations()

    assert yaml.safe_load(selected.read_text(encoding="utf-8"))["schema_version"] == 2
    assert yaml.safe_load(legacy.read_text(encoding="utf-8"))["schema_version"] == 1


def test_namespaced_pivot_activation_stands_down_without_legacy_scan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="pivots",
        repository="Example-Org/Pivot-Marketplace",
    )
    _select(monkeypatch, context, payload)
    monkeypatch.setattr(
        pivots,
        "resolve_active_plugins",
        lambda: pytest.fail("legacy plugin activation must not run"),
    )

    report = cast(Callable[[], ActivationReport], pivots._resolve_activation)()

    assert not report.active


def test_namespaced_project_state_uses_stable_repository_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tmp_path, "payload")
    context, plugin_root = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="project-state",
        repository="Example-Org/Project-State-Marketplace",
    )
    _select(monkeypatch, context, payload)
    _register_repo(
        "example",
        "git@github.com:Example-Org/Example-Repo.git",
    )

    state_root = project_state.ensure_project_state("example")

    assert config.project_dir("example") == state_root
    config.set_active_project("example")
    assert config.tracking_dir() == state_root / "worktrees"
    identity_path = state_root.parent / "identity.json"
    identity = json.loads(identity_path.read_text(encoding="utf-8"))
    assert identity["repositoryId"].startswith("repo-")
    assert identity["normalizedRemote"] == (
        "network:github.com/example-org/example-repo"
    )
    assert state_root.is_relative_to(plugin_root.parents[1] / "repos")
    assert doctor._overlay_path("~/.legacy-example", "example") == (
        state_root / "config.yaml"
    )


def test_ownership_scan_survives_a_duplicate_remote_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Installation-cell regression (copilot-extensions PR #7102): a
    conflicting (duplicate-key) ``remote`` entry anywhere in repos.yaml must
    not silently select a wrong remote for either registered project, nor
    abort the whole ownership scan with an uncaught exception -- every
    project whose ledger routes through that corrupt registry must surface
    an explicit 'project-unavailable' finding, and the scan must stay
    complete=false rather than claim a clean result. The ownership fixtures
    in test_producer_views.py replace cfg.project_dir() outright and never
    exercise this real namespaced lookup path."""
    from agent_worktrees import installer, producer_view_scan

    payload = _payload(tmp_path, "payload")
    context, _plugin_root = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="ownership-scan",
        repository="Example-Org/Ownership-Scan-Marketplace",
    )
    _select(monkeypatch, context, payload)
    _register_repo("good", "https://github.com/Example-Org/Good-Repo.git")
    good_state = project_state.ensure_project_state("good")
    (good_state / "worktrees").mkdir(parents=True, exist_ok=True)

    # Corrupt the registry in place with a duplicate `remote:` key under a
    # second project, after "good"'s own state root already exists.
    registry_paths.registry_path("repos.yaml").write_text(
        "repos:\n"
        "  good:\n"
        "    remote: https://github.com/Example-Org/Good-Repo.git\n"
        "  bad:\n"
        "    remote: https://github.com/Example-Org/Bad-Repo-A.git\n"
        "    remote: https://github.com/Example-Org/Bad-Repo-B.git\n",
        encoding="utf-8",
    )
    installer.projects_yaml_path().parent.mkdir(parents=True, exist_ok=True)
    installer.projects_yaml_path().write_text(
        "projects:\n  good: {}\n  bad: {}\n", encoding="utf-8",
    )

    snapshot = producer_view_scan.scan_ownership()

    assert not snapshot["complete"]
    issues_by_subject = {i["subject"]: i["code"] for i in snapshot["issues"]}
    assert issues_by_subject.get("good") == "project-unavailable"
    assert issues_by_subject.get("bad") == "project-unavailable"


def test_ownership_scan_reports_uncertainty_for_a_linked_repos_registry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Installation-cell regression (copilot-extensions PR #7102): a
    symlink/reparse-point repos.yaml must not be silently skipped while
    cfg.project_dir() still follows it through its own strict read -- it
    must be recorded as uncertainty (an incomplete snapshot with suppressed
    current owners), not a falsely complete result built on a routing input
    this scan itself refused."""
    from agent_worktrees import installer, producer_view_scan

    payload = _payload(tmp_path, "payload")
    context, _plugin_root = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="ownership-scan-link",
        repository="Example-Org/Ownership-Scan-Link-Marketplace",
    )
    _select(monkeypatch, context, payload)
    _register_repo("good", "https://github.com/Example-Org/Good-Repo.git")
    good_state = project_state.ensure_project_state("good")
    (good_state / "worktrees").mkdir(parents=True, exist_ok=True)

    repos_path = registry_paths.registry_path("repos.yaml")
    real = repos_path.with_name("repos-real.yaml")
    repos_path.rename(real)
    try:
        repos_path.symlink_to(real)
    except OSError:
        pytest.skip("symlink creation unavailable on this platform")
    installer.projects_yaml_path().parent.mkdir(parents=True, exist_ok=True)
    installer.projects_yaml_path().write_text(
        "projects:\n  good: {}\n", encoding="utf-8",
    )

    snapshot = producer_view_scan.scan_ownership()

    assert not snapshot["complete"]
    issues_by_subject = {i["subject"]: i["code"] for i in snapshot["issues"]}
    assert issues_by_subject.get("repos") == "registry-unavailable"
    assert all(e["current_owner"] is None for e in snapshot["entries"])


def test_same_repository_has_same_id_but_isolated_cell_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first_payload = _payload(tmp_path, "first-payload")
    second_payload = _payload(tmp_path, "second-payload")
    first_context, _ = _stamp(
        tmp_path / "durable",
        first_payload,
        marketplace="first-project-state",
        repository="Example-Org/First-State-Marketplace",
    )
    second_context, _ = _stamp(
        tmp_path / "durable",
        second_payload,
        marketplace="second-project-state",
        repository="Example-Org/Second-State-Marketplace",
    )
    remote = "https://github.com/Example-Org/Example-Repo.git"

    _select(monkeypatch, first_context, first_payload)
    _register_repo("first-name", remote)
    first_state = project_state.ensure_project_state("first-name")
    (first_state / "config.yaml").write_text("cell: first\n", encoding="utf-8")

    _select(monkeypatch, second_context, second_payload)
    _register_repo("second-name", remote)
    second_state = project_state.ensure_project_state("second-name")
    (second_state / "config.yaml").write_text("cell: second\n", encoding="utf-8")

    assert first_state.parent.name == second_state.parent.name
    assert first_state != second_state
    assert (first_state / "config.yaml").read_text(encoding="utf-8") == (
        "cell: first\n"
    )
    assert (second_state / "config.yaml").read_text(encoding="utf-8") == (
        "cell: second\n"
    )


def test_default_remote_port_does_not_change_repository_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="default-port",
        repository="Example-Org/Default-Port-Marketplace",
    )
    _select(monkeypatch, context, payload)
    _register_repo(
        "example",
        "https://github.com:443/example/repo.git",
    )
    first = project_state.ensure_project_state("example")
    _register_repo(
        "example",
        "https://github.com/example/repo.git",
    )
    second = project_state.ensure_project_state("example")

    assert first == second


def test_relative_remote_cannot_own_namespaced_project_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="relative-remote",
        repository="Example-Org/Relative-Remote-Marketplace",
    )
    _select(monkeypatch, context, payload)
    _register_repo("example", "origin")

    with pytest.raises(ValueError, match="not an absolute stable identity"):
        project_state.ensure_project_state("example")


def test_removing_the_last_repo_leaves_a_valid_empty_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An empty registry (no srcroot/account_map/repos) must round-trip as a
    valid mapping baseline, not an all-comment document the reader treats as
    invalid -- otherwise the very next write raises RegistryConflictError
    with no actual concurrent change."""
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="empty-registry-roundtrip",
        repository="Example-Org/Empty-Registry-Marketplace",
    )
    _select(monkeypatch, context, payload)
    _register_repo("example", "https://github.com/example/repo.git")

    assert repos.remove_repo("example") is True
    assert repos.read_registry().repos == {}

    _register_repo("second", "https://github.com/example/second.git")
    assert "second" in repos.read_registry().repos


def test_concurrent_identity_publication_is_idempotent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="concurrent-project-state",
        repository="Example-Org/Concurrent-State-Marketplace",
    )
    _select(monkeypatch, context, payload)
    _register_repo("example", "https://github.com/example/repo.git")

    with ThreadPoolExecutor(max_workers=2) as pool:
        roots = list(pool.map(
            lambda _index: project_state.ensure_project_state("example"),
            range(2),
        ))

    assert roots[0] == roots[1]


def test_failed_identity_publication_leaves_no_partial_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="interrupted-project-state",
        repository="Example-Org/Interrupted-State-Marketplace",
    )
    _select(monkeypatch, context, payload)
    _register_repo("example", "https://github.com/example/repo.git")
    original_publish = project_state._publish_receipt
    monkeypatch.setattr(
        project_state,
        "_publish_receipt",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("interrupted")
        ),
    )

    with pytest.raises(OSError, match="interrupted"):
        project_state.ensure_project_state("example")

    cell_root = Path(_context()["cellRoot"])
    assert not list((cell_root / "repos").glob("*/identity.json"))
    monkeypatch.setattr(project_state, "_publish_receipt", original_publish)
    assert project_state.ensure_project_state("example").is_dir()


def test_namespaced_project_state_requires_identity_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="missing-project-identity",
        repository="Example-Org/Missing-Project-Identity-Marketplace",
    )
    _select(monkeypatch, context, payload)
    _register_repo("example", "https://github.com/example/repo.git")

    with pytest.raises(ValueError, match="identity receipt is unreadable"):
        config.project_dir("example")


def test_namespaced_registration_persists_cell_config_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="registration",
        repository="Example-Org/Registration-Marketplace",
    )
    _select(monkeypatch, context, payload)
    _register_repo("example", "https://github.com/example/repo.git")
    monkeypatch.setattr(output, "ok", lambda *_args, **_kwargs: None)

    with pytest.raises(ValueError, match="identity receipt is unreadable"):
        config.project_dir("example")

    repository = tmp_path / "registered-checkout"
    repository.mkdir()
    (repository / ".git").mkdir()
    installer.register_project("example", repo_dir=repository)

    entry = installer.read_projects_registry()["projects"]["example"]
    assert Path(entry["config_dir"]) == config.project_dir("example")


def test_namespaced_first_adoption_prepares_identity_before_project_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="first-adoption",
        repository="Example-Org/First-Adoption-Marketplace",
    )
    _select(monkeypatch, context, payload)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    monkeypatch.setattr(
        m.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0,
            stdout="https://github.com/example/repo.git\n",
        ),
    )

    assert prepare_namespaced_project_state(
        "example", repo_dir, "windows"
    )
    assert config.project_dir("example").is_dir()


def test_namespaced_doctor_reports_and_repairs_missing_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="doctor-project-state",
        repository="Example-Org/Doctor-State-Marketplace",
    )
    _select(monkeypatch, context, payload)
    _register_repo("example", "https://github.com/example/repo.git")
    installer.write_projects_registry({
        "projects": {
            "example": {
                "config_dir": "~/.example",
                "expose_agent": True,
            }
        }
    })

    findings = doctor.diagnose()

    assert any(f.kind == "project_identity_invalid" for f in findings)
    fixed = doctor.reconcile(fix=True)
    assert any(
        f.kind == "project_identity_invalid" and f.fixed
        for f in fixed
    )
    assert config.project_dir("example").is_dir()


def test_namespaced_doctor_reports_filesystem_repair_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="doctor-permission",
        repository="Example-Org/Doctor-Permission-Marketplace",
    )
    _select(monkeypatch, context, payload)
    _register_repo("example", "https://github.com/example/repo.git")
    installer.write_projects_registry({
        "projects": {
            "example": {
                "config_dir": "~/.example",
                "expose_agent": True,
            }
        }
    })
    monkeypatch.setattr(
        project_state,
        "ensure_project_state",
        lambda _project: (_ for _ in ()).throw(PermissionError("denied")),
    )

    findings = doctor.reconcile(fix=True)

    identity = next(
        f for f in findings if f.kind == "project_identity_invalid"
    )
    assert not identity.fixed
    assert not identity.fixable
    assert "denied" in identity.fix_detail


def test_namespaced_doctor_repairs_repo_entry_before_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="doctor-missing-repo",
        repository="Example-Org/Doctor-Missing-Repo-Marketplace",
    )
    _select(monkeypatch, context, payload)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "remote",
            "add",
            "origin",
            "https://github.com/example/repo.git",
        ],
        check=True,
    )
    installer.write_projects_registry({
        "projects": {
            "example": {
                "anchor": str(repo_dir),
                "config_dir": "~/.example",
                "expose_agent": True,
            }
        }
    })

    findings = doctor.reconcile(fix=True)

    assert any(f.kind == "missing_repo_entry" and f.fixed for f in findings)
    assert any(f.kind == "project_identity_invalid" and f.fixed for f in findings)
    assert config.project_dir("example").is_dir()


def test_namespaced_doctor_reports_repo_registry_write_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tmp_path, "payload")
    context, _ = _stamp(
        tmp_path / "durable",
        payload,
        marketplace="doctor-registry-write",
        repository="Example-Org/Doctor-Registry-Write-Marketplace",
    )
    _select(monkeypatch, context, payload)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "remote",
            "add",
            "origin",
            "https://github.com/example/repo.git",
        ],
        check=True,
    )
    installer.write_projects_registry({
        "projects": {
            "example": {
                "anchor": str(repo_dir),
                "config_dir": "~/.example",
                "expose_agent": True,
            }
        }
    })
    monkeypatch.setattr(
        repos,
        "write_registry",
        lambda _registry: (_ for _ in ()).throw(PermissionError("denied")),
    )

    findings = doctor.reconcile(fix=True)

    missing = next(f for f in findings if f.kind == "missing_repo_entry")
    assert not missing.fixed
    assert not missing.fixable
    assert "denied" in missing.fix_detail
    assert any(f.kind == "registry_write_failed" for f in findings)


@pytest.mark.parametrize("legacy_grant", [False, True])
def test_cross_repo_guard_isolates_shared_checkout_by_installation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, legacy_grant: bool
) -> None:
    scripts = PLUGIN_ROOT / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    guard = _load_script("cell_test_cross_repo_guard", scripts / "cross_repo_guard.py")
    payload = _payload(tmp_path, "payload")
    cells = [
        _stamp(
            tmp_path / "durable", payload,
            marketplace=label, repository=f"Example-Org/{label}",
        )
        for label in ("unprotected", "protected")
    ]
    import guarded_anchor_map as reader

    consumer = tmp_path / "consumer"
    (consumer / ".git").mkdir(parents=True)
    (consumer / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    target = tmp_path / "delegated" / "never-written.txt"
    (target.parent / ".git").mkdir(parents=True)
    (target.parent / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    for root in (consumer, target.parent):
        (root / ".git" / "objects").mkdir()
        (root / ".git" / "refs").mkdir()
    request = {
        "toolName": "create", "cwd": str(consumer),
        "toolArgs": {"path": str(target)},
    }
    legacy = tmp_path / ".agent-worktrees"
    legacy.mkdir()
    for index, (_, root) in enumerate(cells):
        path = reader.map_path(consumer, root)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({
            "schema": reader.SCHEMA, "version": reader.VERSION,
            "source_root": reader.canonical(consumer), "registry_root": reader.canonical(root),
            "source_identity": reader.repository_identity(consumer),
            "inventory_authority": "complete", "generation": "fixture",
            "roots": [] if index == 0 else [{
                "name": "delegated", "delegate": "agent-bridge", "path": str(target.parent),
                "locus": None, "identity": reader.repository_identity(target.parent),
            }],
        }))
    if legacy_grant:
        (legacy / "allow-edits.json").write_text(json.dumps({"grants": {
            "delegated": {"expires_at_ms": 9999999999999},
        }}), encoding="utf-8")
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: pytest.fail("hook started a subprocess"),
    )
    client = _load_script("cell_test_hook_client", scripts / "hook_client.py")
    registry = SimpleNamespace(resolve_registry_root=guard.resolve_registry_root)
    other_policy = SimpleNamespace(decide=lambda *args, **kwargs: None)
    monkeypatch.setattr(
        client, "_load_sibling",
        lambda name: guard if name == "cross_repo_guard.py" else (
            registry if name == "registry_root.py" else other_policy
        ),
    )
    for index in (0, 1, 0, 1):
        context, _ = cells[index]
        _select(monkeypatch, context, payload)
        decision = guard.decide(request, home=tmp_path)
        if index:
            assert decision and decision["permissionDecision"] == "deny"
        else:
            assert decision is None
        assert client.decide(
            "preToolUse", request, home=tmp_path, require_policy=True,
        ) == (decision or {})
    assert all(reader.read_map(consumer, root).status == "ready" for _, root in cells)
    (cells[1][1] / "allow-edits.json").write_text(json.dumps({"grants": {
        "delegated": {"expires_at_ms": 9999999999999},
    }}), encoding="utf-8")
    assert client.decide(
        "preToolUse", request, home=tmp_path, require_policy=True,
    ) == {}
    assert not target.exists()


def test_cross_repo_guard_invalid_cell_never_reuses_legacy_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    scripts = PLUGIN_ROOT / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    guard = _load_script("invalid_cell_cross_repo_guard", scripts / "cross_repo_guard.py")
    consumer = tmp_path / "consumer"
    (consumer / ".git").mkdir(parents=True)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "missing.json"))
    monkeypatch.setenv("AGENT_WORKTREES_PAYLOAD_ROOT", str(PLUGIN_ROOT))
    monkeypatch.delenv("COPILOT_PLUGIN_ROOT", raising=False)
    with pytest.raises(ValueError):
        guard.decide({
            "toolName": "create", "cwd": str(consumer),
            "toolArgs": {"path": str(tmp_path / "delegated" / "file")},
        }, home=tmp_path)
