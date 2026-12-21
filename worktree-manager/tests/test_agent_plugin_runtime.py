"""Tests for the generic agent-* installed-runtime resolver.

Extracted from ``engine_client.py``'s agent-worktrees-specific resolution
(Phase 3b/4 follow-on, worktree-manager-control-plane effort). These tests
prove: (1) the legacy marker-selected-slot behavior is preserved for any
plugin id, (2) the namespaced root is only ever considered when the SAME
vendored installation-mode policy every agent-* plugin's own bootstrap reads
says marketplace cells are enabled, (3) an absent/disabled policy or a
foreign/invalid explicit context always falls back to legacy -- exactly the
resolver's own "absent policy selects legacy" default, and (4) a forged
receipt that merely claims the right ``pluginId`` is rejected outright, even
with an enabled policy, because it fails the real ``validate_context_receipt``
schema/canonical-path checks.
"""

from __future__ import annotations

import json
import base64
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import venv

import pytest
from agent_procutil import no_window_kwargs

from worktree_manager import agent_plugin_runtime as apr

from _installation_context_fixtures import namespaced_fixture, patch_profile


def _python_path(slot: Path) -> Path:
    return slot / ("Scripts/python.exe" if apr.os.name == "nt" else "bin/python")


def _write_slot(slot: Path) -> Path:
    python = _python_path(slot)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("", encoding="utf-8")
    (slot / ".install-complete.json").write_text("{}", encoding="utf-8")
    return python


def _assert_command(command, python, module):
    assert command == [str(python), "-B", "-m", module]


def _write_policy(profile: Path, *, enabled: bool) -> None:
    policy_dir = profile / ".copilot-extensions"
    policy_dir.mkdir(parents=True, exist_ok=True)
    (policy_dir / "installation-mode.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.installation-mode",
            "version": 1,
            "installationMode": {"enabled": enabled},
        }),
        encoding="utf-8",
    )


@pytest.mark.parametrize("case", ["ready", "missing", "foreign-cell", "invalid-selector"])
def test_terminal_monitor_resolves_selected_shared_app_without_migration_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from worktree_manager import terminal_bridge

    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("AGENT_WORKTREES_HOME", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    suite = tmp_path / ".copilot-extensions"
    app = suite / "apps" / "agent-worktrees"
    legacy = tmp_path / ".agent-worktrees"
    manifest = json.dumps({
        "service": "agent-worktrees", "source": {"plugin": "agent-worktrees"},
    })
    for root in (legacy,) if case == "missing" else (legacy, app):
        slot = root / "versions" / "1.2.3"
        _write_slot(slot)
        (root / "current-version").write_text(slot.name, encoding="utf-8")
        (root / "deploy-manifest.json").write_text(manifest, encoding="utf-8")
    suite.mkdir(exist_ok=True)
    (suite / "install-footprint").write_text(
        "invalid" if case == "invalid-selector" else "new", encoding="utf-8",
    )
    if case == "foreign-cell":
        monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(suite / "unproven-cell.json"))
    assert terminal_bridge._default_runtime_home() == (app if case == "ready" else None)


@pytest.mark.parametrize("layout", ["flat", "application"])
def test_resolved_installed_engine_caches_outside_selected_slot(monkeypatch, tmp_path, layout):
    from worktree_manager import engine_client

    root = tmp_path / ".agent-worktrees"
    slot = root / "versions" / "1.2.3"
    environment_root = slot / ".venv" if layout == "application" else slot
    venv.EnvBuilder(with_pip=False).create(environment_root)
    (slot / ".install-complete.json").write_text(json.dumps({
        "version": slot.name, "completed_at": "2026-11-01T11:00:00Z",
        "pid": 1, "payload_hash": "a" * 64,
    }), encoding="utf-8")
    (root / "current-version").write_text(slot.name, encoding="utf-8")
    (root / "deploy-manifest.json").write_text(json.dumps({
        "service": "agent-worktrees", "source": {"plugin": "agent-worktrees"},
    }), encoding="utf-8")
    site = environment_root / (
        "Lib/site-packages" if os.name == "nt"
        else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    )
    package = site / "agent_worktrees"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("VALUE = 42\n", encoding="utf-8")
    (package / "__main__.py").write_text(
        "import agent_worktrees, json, sys\n"
        "print(json.dumps([agent_worktrees.VALUE, agent_worktrees.__cached__, sys.argv[1:]]))\n",
        encoding="utf-8",
    )
    record = site / "agent_worktrees.dist-info" / "RECORD"
    record.parent.mkdir()
    def record_module():
        digest = base64.urlsafe_b64encode(
            hashlib.sha256((package / "__init__.py").read_bytes()).digest()
        ).decode().rstrip("=")
        record.write_text(f"agent_worktrees/__init__.py,sha256={digest},11\n", encoding="utf-8")

    record_module()
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    invocation = apr.resolve_installed_plugin_invocation("agent-worktrees")
    assert invocation is not None and invocation[1] == root
    command = engine_client.installed_engine_command()
    assert command == invocation[0]
    environment = dict(os.environ)
    child_env = dict(environment)
    child_env.pop("PYTHONDONTWRITEBYTECODE", None)
    child_env.pop("PYTHONPYCACHEPREFIX", None)

    def snapshot():
        return {
            str(path.relative_to(slot)): (
                path.read_bytes() if path.is_file() else None,
                path.stat().st_mtime_ns, path.stat().st_ctime_ns, path.stat().st_ino,
            )
            for path in (slot, *slot.rglob("*"))
        }

    before = snapshot()
    cached_before = None
    for _ in range(2):
        result = subprocess.run(
            [*command, "argument with spaces"], env=child_env, cwd=tmp_path,
            capture_output=True, text=True, timeout=20, **no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        output = json.loads(result.stdout)
        assert output[0] == 42 and output[2] == ["argument with spaces"]
        cached = Path(output[1])
        assert cached.is_relative_to(Path(command[2].split("=", 1)[1]))
        current = (cached.read_bytes(), cached.stat().st_mtime_ns, cached.stat().st_ino)
        if cached_before is not None:
            assert current == cached_before
        cached_before = current
        assert snapshot() == before
    assert dict(os.environ) == environment
    module = package / "__init__.py"
    timestamp = module.stat().st_mtime_ns
    module.write_text("VALUE = 84\n", encoding="utf-8")
    os.utime(module, ns=(timestamp, timestamp))
    record_module()
    replacement = engine_client.installed_engine_command()
    assert replacement[:2] == command[:2] and replacement[3:] == command[3:]
    assert replacement[2] != command[2]
    result = subprocess.run(
        replacement, env=child_env, cwd=tmp_path,
        capture_output=True, text=True, timeout=20, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[0] == 84


@pytest.mark.parametrize("layout", ["flat", "application"])
def test_selected_environment_monitor_is_reused_without_spawning(tmp_path, monkeypatch, layout):
    from worktree_manager.production_picker import monitor_roots

    root = tmp_path / ".agent-worktrees"
    slot = root / "versions" / "1.2.3"
    environment = slot / ".venv" if layout == "application" else slot
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    python.touch()
    (slot / ".install-complete.json").write_text("{}")
    (root / "current-version").write_text(slot.name)
    (root / "deploy-manifest.json").write_text(json.dumps({
        "service": "agent-worktrees", "source": {"plugin": "agent-worktrees"},
    }))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(monitor_roots, "automatic_maintenance_enabled", lambda: True)
    monkeypatch.setattr(monitor_roots, "status_monitor_enabled", lambda: True)
    monkeypatch.setattr(monitor_roots, "_lock_is_live", lambda data: True)
    monkeypatch.setattr(monitor_roots, "_read_lock", lambda path: {
        "pid": 123, "start_time": "1", "prefix": str(environment), "mux": True,
    })
    monkeypatch.setattr(
        monitor_roots, "_spawn_status_monitor",
        lambda argv: pytest.fail("the selected environment already has a healthy monitor"),
    )
    assert monitor_roots._current_engine_prefix() == os.path.realpath(environment)
    for _ in range(2):
        assert monitor_roots.ensure_status_monitor_running() is True


@pytest.fixture(autouse=True)
def _clean_context(monkeypatch):
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.delenv("COPILOT_PLUGIN_ROOT", raising=False)


def test_legacy_resolution_is_generic_over_plugin_id(monkeypatch, tmp_path):
    root = tmp_path / ".agent-bridge"
    slot = root / "versions" / "9.9.9"
    python = _write_slot(slot)
    (root / "current-version").write_text("9.9.9", encoding="utf-8")
    (root / "deploy-manifest.json").write_text(
        json.dumps({
            "service": "agent-bridge",
            "source": {"plugin": "agent-bridge", "version": "9.9.9"},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    _assert_command(apr.resolve_installed_plugin_command("agent-bridge"), python, "agent_bridge")


def test_legacy_resolution_skips_a_complete_slot_missing_its_interpreter(
    monkeypatch, tmp_path
):
    """current-version can name a slot that is marked complete but whose
    interpreter is missing/damaged (e.g. a partially-cleaned venv). The
    resolver must keep trying last-known-good / the newest remaining slot,
    not fail the whole lookup the moment the first candidate's marker exists."""
    root = tmp_path / ".agent-bridge"
    damaged_slot = root / "versions" / "9.9.9"
    damaged_slot.mkdir(parents=True)
    (damaged_slot / ".install-complete.json").write_text("{}", encoding="utf-8")
    # No python executable under damaged_slot.
    good_slot = root / "versions" / "9.9.8"
    good_python = _write_slot(good_slot)
    (root / "current-version").write_text("9.9.9", encoding="utf-8")
    (root / "last-known-good").write_text("9.9.8", encoding="utf-8")
    (root / "deploy-manifest.json").write_text(
        json.dumps({
            "service": "agent-bridge",
            "source": {"plugin": "agent-bridge", "version": "9.9.9"},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    _assert_command(apr.resolve_installed_plugin_command("agent-bridge"), good_python, "agent_bridge")


def test_legacy_root_never_accepts_a_bare_install_json(monkeypatch, tmp_path):
    """A forged ``install.json`` dropped directly into the legacy root must
    never be trusted -- only ``deploy-manifest.json`` authorizes a legacy
    root. Accepting install.json there too would let a forged receipt bypass
    the real namespaced-receipt validation entirely."""
    root = tmp_path / ".agent-bridge"
    slot = root / "versions" / "9.9.9"
    _write_slot(slot)
    (root / "current-version").write_text("9.9.9", encoding="utf-8")
    (root / "install.json").write_text(
        json.dumps({"pluginId": "agent-bridge"}), encoding="utf-8"
    )
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    assert apr.resolve_installed_plugin_command("agent-bridge") is None


def test_plugin_id_path_traversal_is_rejected():
    """A plugin id must never be interpolated into a filesystem path
    unvalidated -- ``"agent-foo/../../target"`` (or any value containing a
    path separator, or ``.``/``..``) must be refused outright rather than
    silently escaping the intended state root."""
    for hostile in ("agent-foo/../../target", "..", ".", "a/b", "a\\b", ""):
        with pytest.raises(ValueError):
            apr.legacy_plugin_root(hostile)
        with pytest.raises(ValueError):
            apr.resolve_installed_plugin_slot(hostile)


def test_invalid_policy_blocks_resolution_even_with_a_valid_legacy_install(
    monkeypatch, tmp_path,
):
    """A malformed (present-but-invalid) policy file is a different case
    from an ABSENT one: agent-* runtime gates fail closed on it rather than
    silently degrading to legacy, and Worktree Manager must not disagree."""
    root = tmp_path / ".agent-bridge"
    slot = root / "versions" / "9.9.9"
    _write_slot(slot)
    (root / "current-version").write_text("9.9.9", encoding="utf-8")
    (root / "deploy-manifest.json").write_text(
        json.dumps({
            "service": "agent-bridge",
            "source": {"plugin": "agent-bridge", "version": "9.9.9"},
        }),
        encoding="utf-8",
    )
    (tmp_path / ".copilot-extensions").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".copilot-extensions" / "installation-mode.json").write_text(
        "not valid json at all", encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    patch_profile(monkeypatch, apr, tmp_path)
    assert apr.resolve_installed_plugin_command("agent-bridge") is None


def test_marketplace_cells_enabled_defaults_false_without_policy(tmp_path):
    assert apr.marketplace_cells_enabled(os_profile=tmp_path) is False


def test_marketplace_cells_enabled_reads_global_policy_bit(tmp_path):
    _write_policy(tmp_path, enabled=True)
    assert apr.marketplace_cells_enabled(os_profile=tmp_path) is True
    _write_policy(tmp_path, enabled=False)
    assert apr.marketplace_cells_enabled(os_profile=tmp_path) is False


def test_namespaced_root_used_when_policy_enabled_and_context_matches(
    monkeypatch, tmp_path
):
    home = tmp_path / "home"
    home.mkdir()
    install, python = namespaced_fixture(home, windows=apr.os.name == "nt")
    _write_policy(home, enabled=True)
    patch_profile(monkeypatch, apr, home)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(install))
    # No legacy root exists at all -- proves namespaced resolution, not a
    # coincidental legacy hit.
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "no-legacy-here"))
    _assert_command(apr.resolve_installed_plugin_command("agent-worktrees"), python, "agent_worktrees")


def test_call_scoped_context_is_authoritative_without_changing_process_environment(
    monkeypatch, tmp_path,
):
    home = tmp_path / "home"
    home.mkdir()
    install, python = namespaced_fixture(home, windows=apr.os.name == "nt")
    _write_policy(home, enabled=True)
    patch_profile(monkeypatch, apr, home)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    legacy = home / ".agent-worktrees"
    _write_slot(legacy / "versions/0.1.0")
    (legacy / "current-version").write_text("0.1.0")
    (legacy / "deploy-manifest.json").write_text(json.dumps({
        "service": "agent-worktrees", "source": {"plugin": "agent-worktrees"},
    }))
    environment = {
        **os.environ, "AGENT_HOME": str(home), "COPILOT_EXTENSIONS_CONTEXT": str(install),
    }
    _assert_command(apr.resolve_installed_plugin_command(
        "agent-worktrees", environment=environment,
    ), python, "agent_worktrees")
    environment["COPILOT_EXTENSIONS_CONTEXT"] = str(home / "missing/install.json")
    assert apr.resolve_installed_plugin_command(
        "agent-worktrees", environment=environment,
    ) is None
    assert "COPILOT_EXTENSIONS_CONTEXT" not in os.environ


@pytest.mark.parametrize("pointer_exists", [False, True])
@pytest.mark.parametrize(
    ("scenario", "policy_enabled", "selection"),
    [
        ("legacy-missing-policy", False, "legacy"),
        ("legacy-disabled-policy", False, "legacy"),
        ("active", True, "namespaced"),
        ("invalid-policy", False, None),
        ("unsupported-policy", False, None),
        ("unactivated", True, "legacy"),
        ("deactivation-required", False, None),
        ("stale-activation", True, None),
        ("maintenance", True, None),
    ],
)
def test_runtime_inspection_uses_real_read_only_primitive(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pointer_exists: bool,
    scenario: str,
    policy_enabled: bool,
    selection: str | None,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    legacy = home / ".agent-worktrees"
    legacy_python = _write_slot(legacy / "versions" / "0.0.1")
    (legacy / "current-version").write_text("0.0.1", encoding="utf-8")
    (legacy / "deploy-manifest.json").write_text(
        json.dumps({
            "service": "agent-worktrees",
            "source": {"plugin": "agent-worktrees", "version": "0.0.1"},
        }),
        encoding="utf-8",
    )
    namespaced_python: Path | None = None
    if scenario != "legacy-missing-policy":
        _write_policy(home, enabled=policy_enabled)
    if not scenario.startswith("legacy-"):
        install, namespaced_python = namespaced_fixture(
            home, windows=apr.os.name == "nt", activated=scenario != "unactivated",
        )
        monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(install))
        if scenario == "invalid-policy":
            (home / ".copilot-extensions" / "installation-mode.json").write_text(
                "not valid json\n", encoding="utf-8",
            )
        elif scenario == "unsupported-policy":
            policy = home / ".copilot-extensions" / "installation-mode.json"
            value = json.loads(policy.read_text(encoding="utf-8"))
            value["version"] = 2
            policy.write_text(json.dumps(value), encoding="utf-8")
        elif scenario == "stale-activation":
            value = json.loads(install.read_text(encoding="utf-8"))
            value["generation"] += 1
            install.write_text(json.dumps(value), encoding="utf-8")
        elif scenario == "maintenance":
            (install.parent / "maintenance").write_text("", encoding="utf-8")
    patch_profile(monkeypatch, apr, home)
    monkeypatch.setenv("AGENT_HOME", str(home))
    if pointer_exists:
        pointer = home / ".copilot-extensions" / "agent-worktrees" / "runtime-root"
        pointer.parent.mkdir(parents=True)
        pointer.write_text("retained-foreign-pointer\n", encoding="utf-8")
    primitive = apr._load_installation_context()
    assert primitive is not None
    attempted_mutations: list[bool] = []

    def fail_mutation(*args: object, **kwargs: object) -> None:
        attempted_mutations.append(True)
        raise AssertionError("runtime inspection entered lifecycle mutation")

    for name in (
        "_atomic_write_json", "_atomic_write_text", "stamp_context",
        "compare_and_swap_activation", "_DirectoryLock",
    ):
        monkeypatch.setattr(primitive, name, fail_mutation)

    def snapshot() -> dict[str, tuple[bool, int, bytes | None]]:
        return {
            path.relative_to(tmp_path).as_posix(): (
                path.is_dir(), path.stat().st_mtime_ns,
                path.read_bytes() if path.is_file() else None,
            )
            for path in tmp_path.rglob("*")
        }

    before = snapshot()
    selected_python = (
        namespaced_python if selection == "namespaced" else legacy_python
    )
    for _ in range(2):
        assert apr.marketplace_cells_enabled(os_profile=home) is policy_enabled
        assert not attempted_mutations
        assert snapshot() == before
        command = apr.resolve_installed_plugin_command("agent-worktrees")
        if selection is None:
            assert command is None
        else:
            _assert_command(command, selected_python, "agent_worktrees")
        assert not attempted_mutations
        assert snapshot() == before


def test_namespaced_root_ignored_when_policy_disabled(monkeypatch, tmp_path):
    """The core 'same config' guarantee: an explicit context alone is never
    enough. Absent (or explicitly false) policy always falls back to legacy,
    exactly like a plugin's own bootstrap would for the same file."""
    home = tmp_path / "home"
    home.mkdir()
    install, _python = namespaced_fixture(home, windows=apr.os.name == "nt")
    patch_profile(monkeypatch, apr, home)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(install))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "no-legacy-here"))
    assert apr.resolve_installed_plugin_command("agent-worktrees") is None


def test_namespaced_root_ignored_when_context_names_a_different_plugin(
    monkeypatch, tmp_path
):
    home = tmp_path / "home"
    home.mkdir()
    install, _python = namespaced_fixture(home, windows=apr.os.name == "nt")
    _write_policy(home, enabled=True)
    patch_profile(monkeypatch, apr, home)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(install))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "no-legacy-here"))
    assert apr.resolve_installed_plugin_command("agent-bridge") is None


def test_namespaced_root_ignored_when_receipt_is_not_a_real_installation(
    monkeypatch, tmp_path
):
    """The core injection-safety guarantee: a directory with a minimal
    ``{"pluginId": ...}`` JSON blob (no valid namespace.json, no canonical
    marketplace-id, not at its canonical path) must never be accepted, even
    when the policy is enabled and the pluginId matches. Only a receipt that
    validates against the real installation-context schema is trusted."""
    home = tmp_path / "home"
    home.mkdir()
    _write_policy(home, enabled=True)
    patch_profile(monkeypatch, apr, home)
    forged = tmp_path / "attacker-controlled" / "install.json"
    forged.parent.mkdir(parents=True)
    forged.write_text(json.dumps({"pluginId": "agent-worktrees"}), encoding="utf-8")
    forged_slot = forged.parent / "versions" / "9.9.9"
    _write_slot(forged_slot)
    (forged.parent / "current-version").write_text("9.9.9", encoding="utf-8")
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(forged))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "no-legacy-here"))
    assert apr.resolve_installed_plugin_command("agent-worktrees") is None


def test_namespaced_root_ignored_when_never_activated(monkeypatch, tmp_path):
    """A genuine, schema-valid install.json/namespace.json with no matching
    ``installation-activation.json`` (or a stale one) must still be
    rejected: policy alone is not enough, mirroring
    ``libs/peer-launch``'s own governance gate. A never-activated receipt
    resolves to ``actualMode: legacy`` even though the install itself is
    real, so it must fall back to legacy exactly like an absent policy would."""
    home = tmp_path / "home"
    home.mkdir()
    install, _python = namespaced_fixture(
        home, windows=apr.os.name == "nt", activated=False,
    )
    _write_policy(home, enabled=True)
    patch_profile(monkeypatch, apr, home)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(install))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "no-legacy-here"))
    assert apr.resolve_installed_plugin_command("agent-worktrees") is None


def test_deactivating_namespaced_cell_blocks_legacy_fallback_too(
    monkeypatch, tmp_path
):
    """When a cell is genuinely, currently namespaced-active but the policy
    has just flipped to legacy (``status: "deactivation-required"``), the
    plugin's own dispatcher keeps using the namespaced runtime through the
    transition -- and the legacy root may itself be a retired, tombstoned
    artifact of that same transition. Falling through to an ALSO-present
    legacy install here would disagree with what the plugin is actually
    running; resolution must report unavailable instead."""
    home = tmp_path / "home"
    home.mkdir()
    install, _python = namespaced_fixture(home, windows=apr.os.name == "nt")
    # No policy write -- absent (default disabled) policy with an activated,
    # actually-namespaced cell is exactly the "deactivation-required" shape.
    patch_profile(monkeypatch, apr, home)
    legacy_root = tmp_path / "legacy" / ".agent-worktrees"
    legacy_slot = legacy_root / "versions" / "0.0.1"
    _write_slot(legacy_slot)
    (legacy_root / "current-version").write_text("0.0.1", encoding="utf-8")
    (legacy_root / "deploy-manifest.json").write_text(
        json.dumps({
            "service": "agent-worktrees",
            "source": {"plugin": "agent-worktrees", "version": "0.0.1"},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(install))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "legacy"))
    assert apr.resolve_installed_plugin_command("agent-worktrees") is None


def test_namespaced_context_falls_back_to_legacy_when_both_present(
    monkeypatch, tmp_path
):
    """When policy is enabled and context matches, namespaced wins over an
    ALSO-present legacy install (namespaced is tried first)."""
    home = tmp_path / "home"
    home.mkdir()
    install, namespaced_python = namespaced_fixture(home, windows=apr.os.name == "nt")
    _write_policy(home, enabled=True)
    patch_profile(monkeypatch, apr, home)
    legacy_root = tmp_path / "legacy" / ".agent-worktrees"
    legacy_slot = legacy_root / "versions" / "0.0.1"
    _write_slot(legacy_slot)
    (legacy_root / "current-version").write_text("0.0.1", encoding="utf-8")
    (legacy_root / "deploy-manifest.json").write_text(
        json.dumps({
            "service": "agent-worktrees",
            "source": {"plugin": "agent-worktrees", "version": "0.0.1"},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(install))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "legacy"))
    _assert_command(
        apr.resolve_installed_plugin_command("agent-worktrees"),
        namespaced_python, "agent_worktrees",
    )


def test_canonical_os_profile_never_substitutes_home_on_posix(monkeypatch):
    """The vendored resolver deliberately selects the real passwd-database
    home on POSIX when ``os_profile`` is omitted, specifically to avoid
    trusting a possibly-unset or spoofed ``HOME``. Substituting ``HOME``
    ourselves would let Worktree Manager read a different policy file than
    an agent-* plugin's own bootstrap would for the same account -- so this
    must return ``None`` (never a HOME-derived path) on POSIX, regardless of
    what HOME is set to."""
    monkeypatch.setattr(apr.os, "name", "posix")
    assert apr._canonical_os_profile({"HOME": "/some/spoofed/home"}) is None
    assert apr._canonical_os_profile({}) is None


def test_canonical_os_profile_uses_userprofile_on_windows(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(apr, "os", SimpleNamespace(**{**vars(apr.os), "name": "nt"}))
    assert apr._canonical_os_profile({"USERPROFILE": "C:\\Users\\someone"}) == Path(
        "C:\\Users\\someone"
    )
    assert apr._canonical_os_profile({}) is None


def test_marketplace_cells_enabled_never_disabled_outright_when_profile_is_none(
    monkeypatch, tmp_path
):
    """Regression guard: an early ``if profile is None: return False`` once
    silently disabled every POSIX policy check, since
    ``_canonical_os_profile`` returns ``None`` on POSIX by design. Passing
    ``None`` through must let the vendored resolver derive its own canonical
    profile instead of short-circuiting to ``False``."""
    monkeypatch.setattr(apr, "_canonical_os_profile", lambda environment: None)
    monkeypatch.setattr(apr, "legacy_plugin_root", lambda plugin_id: tmp_path)
    calls = []

    class _Fake:
        @staticmethod
        def resolve_installation_mode(**kwargs):
            calls.append(kwargs)
            return {"policy": {"enabled": True}}

    monkeypatch.setattr(apr, "_load_installation_context", lambda: _Fake())
    assert apr.marketplace_cells_enabled(environment={}) is True
    assert calls and calls[0]["os_profile"] is None
