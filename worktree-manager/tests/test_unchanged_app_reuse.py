"""Tests for verified unchanged-application reuse fast path (Slice 4c / #17736)."""
from __future__ import annotations

from collections.abc import Iterator
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any

import pytest

from worktree_manager import _unchanged_app_reuse as reuse
from worktree_manager import runtime_application_update, runtime_source_update, update_orchestration
from worktree_manager.runtime_source import ResolvedSource
from worktree_manager.runtime_source_config import RuntimeSource


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    )
    return res.stdout.strip()


def _init_repo(tmp_path: Path) -> tuple[Path, str, str, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "root"\n[tool.copilot-extensions.python-projects]\nfleet-manager = "fleet-manager"\n',
        encoding="utf-8",
    )
    fm_dir = repo / "fleet-manager" / "src" / "fleet_manager"
    fm_dir.mkdir(parents=True)
    (fm_dir / "__init__.py").write_text("F = 1\n", encoding="utf-8")
    for plugin in ("agent-vault", "agent-bridge", "agent-worktrees"):
        pdir = repo / "plugins" / plugin
        pdir.mkdir(parents=True)
        (pdir / "pyproject.toml").write_text(f'[project]\nname = "{plugin}"\nversion = "1.0.0"\n', encoding="utf-8")
        (pdir / "mod.py").write_text("V = 1\n", encoding="utf-8")
    wm_dir = repo / "worktree-manager"
    wm_dir.mkdir()
    (wm_dir / "pyproject.toml").write_text('[project]\nname = "worktree-manager"\nversion = "1.0.0"\n', encoding="utf-8")
    (wm_dir / "mod.py").write_text("V = 1\n", encoding="utf-8")
    libs_dir = repo / "libs" / "agent-procutil"
    libs_dir.mkdir(parents=True)
    (libs_dir / "lib.py").write_text("L = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "base")
    c1 = _git(repo, "rev-parse", "HEAD")
    t1 = _git(repo, "rev-parse", "HEAD^{tree}")

    # Commit 2: change ONLY plugins/agent-bridge/mod.py (agent-vault, agent-worktrees, worktree-manager untouched).
    (repo / "plugins" / "agent-bridge" / "mod.py").write_text("V = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "change agent-bridge only")
    c2 = _git(repo, "rev-parse", "HEAD")
    t2 = _git(repo, "rev-parse", "HEAD^{tree}")
    return repo, c1, t1, c2, t2


def _stamp_installed_app(
    apps_root: Path,
    component: str,
    *,
    version: str = "1.0.0+source.deadbeef",
    commit: str,
    tree: str,
    payload_hash: str = "a" * 64,
    extras: list[str] | None = None,
    distributions: dict[str, Any] | None = None,
    marker_env: dict[str, str] | None = None,
) -> Path:
    app_root = apps_root / component
    slot = app_root / "versions" / version
    py_rel = Path(".venv/Scripts/python.exe") if os.name == "nt" else Path(".venv/bin/python")
    (slot / py_rel).parent.mkdir(parents=True, exist_ok=True)
    (slot / py_rel).write_bytes(b"python")
    if os.name != "nt":
        (slot / py_rel).chmod(0o755)
    (slot / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (slot / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (slot / "pyproject.toml").write_text(f'[project]\nname = "{component}"\nversion = "1.0.0"\n', encoding="utf-8")
    top_mod = component.replace("-", "_")
    sp = (
        slot / ".venv" / "Lib" / "site-packages"
        if os.name == "nt"
        else slot / ".venv" / "lib" / "python3.12" / "site-packages"
    )
    (sp / top_mod).mkdir(parents=True, exist_ok=True)
    (sp / top_mod / "__init__.py").write_text("# pkg\n", encoding="utf-8")
    (sp / top_mod / "__main__.py").write_text("def main(): return 0\n", encoding="utf-8")
    for name, body, executable in (
        (f"{component}.sh", "#!/bin/sh\nexec python\n", True),
        (component, "#!/bin/sh\nexec python\n", True),
        (f"{component}.cmd", "@echo off\r\n", False),
        (f"{component}.ps1", "& python\n", False),
        (f"{component}.py", "import sys\n", False),
    ):
        launcher = slot / name
        launcher.write_text(body, encoding="utf-8")
        if executable and os.name != "nt":
            launcher.chmod(0o755)
    (app_root / "current-version").write_text(version + "\n", encoding="utf-8")
    (app_root / "last-known-good").write_text(version + "\n", encoding="utf-8")
    if component != "worktree-manager":
        (slot / "install-success.json").write_text(
            json.dumps({"state": "installed", "version": version}), encoding="utf-8",
        )
    (slot / "runtime-source.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.runtime-source",
            "version": 1,
            "plugin": component,
            "package_version": "1.0.0",
            "runtime_version": version,
            "source_commit": commit,
            "source_tree": tree,
            "assembly_hash": "b" * 64,
        }),
        encoding="utf-8",
    )
    (slot / "application.json").write_text(
        json.dumps({
            "name": component,
            "module": f"{component.replace('-', '_')}.__main__:main",
            "commands": [component],
            "root_environment": (
                "AGENT_BRIDGE_INSTALL_DIR"
                if component == "agent-bridge"
                else f"{component.upper().replace('-', '_')}_ROOT"
            ),
            "setup": [],
            "start": ["__source-start"] if component == "agent-bridge" else [],
            "construction": {
                "extras": list(extras or []),
                "payload_hash": payload_hash,
                "runtime_version": version,
                "wheel_inputs": {
                    "binding": {
                        "target": {
                            "environment": dict(marker_env or reuse.current_marker_environment()),
                        },
                    },
                    "distributions": dict(distributions or {component: {"version": "1.0.0"}}),
                },
            },
        }),
        encoding="utf-8",
    )
    return app_root


def test_exact_and_cross_commit_reuse_and_invalidation_boundaries(tmp_path: Path) -> None:
    repo, c1, t1, c2, t2 = _init_repo(tmp_path)
    apps = tmp_path / "apps"
    for comp in ("agent-vault", "agent-bridge", "agent-worktrees", "worktree-manager"):
        _stamp_installed_app(apps, comp, commit=c1, tree=t1)

    always_complete = lambda _r, _v, _h: True
    always_pub = lambda _s, _d: True
    deadline = time.monotonic() + 30.0

    # 1. Exact commit match (no-op): all healthy apps (including agent-bridge with verified
    #    start-only __source-start contract) are reusable.
    resolved_c1 = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c1, t1, c1, main_head=c1)
    found_c1 = reuse.find_reusable_applications(
        apps, ("agent-vault", "agent-bridge", "agent-worktrees"),
        resolved=resolved_c1, extras={}, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    )
    assert set(found_c1) == {"agent-vault", "agent-bridge", "agent-worktrees"}

    # 1b. agent-bridge with non-empty setup callback fails closed (not reusable).
    bridge_app_json = apps / "agent-bridge" / "versions" / "1.0.0+source.deadbeef" / "application.json"
    saved_bridge_doc = bridge_app_json.read_text(encoding="utf-8")
    modified_bridge = json.loads(saved_bridge_doc)
    modified_bridge["setup"] = ["__setup"]
    bridge_app_json.write_text(json.dumps(modified_bridge), encoding="utf-8")
    assert reuse.installed_slot_if_reusable(
        apps / "agent-bridge", "agent-bridge",
        resolved=resolved_c1, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None
    bridge_app_json.write_text(saved_bridge_doc, encoding="utf-8")

    # 2. Cross-commit incremental update (only agent-bridge changed): vault & worktrees reusable, bridge NOT.
    resolved_c2 = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c2, t2, c2, main_head=c2)
    found_c2 = reuse.find_reusable_applications(
        apps, ("agent-vault", "agent-bridge", "agent-worktrees"),
        resolved=resolved_c2, extras={}, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    )
    assert set(found_c2) == {"agent-vault", "agent-worktrees"}

    # 3. Dependent plugin: if agent-vault depends on agent-bridge in wheel_inputs.distributions,
    #    changing agent-bridge invalidates agent-vault reuse too.
    _stamp_installed_app(
        apps, "agent-vault", commit=c1, tree=t1,
        distributions={"agent-vault": {"version": "1.0.0"}, "agent-bridge": {"version": "1.0.0"}},
    )
    found_dep = reuse.find_reusable_applications(
        apps, ("agent-vault", "agent-worktrees"),
        resolved=resolved_c2, extras={}, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    )
    assert set(found_dep) == {"agent-worktrees"}

    # 4. File moved out of plugins/agent-vault into another plugin must invalidate agent-vault (--no-renames).
    _stamp_installed_app(apps, "agent-vault", commit=c2, tree=t2)
    _git(repo, "mv", "plugins/agent-vault/mod.py", "plugins/agent-bridge/moved_from_vault.py")
    _git(repo, "commit", "--quiet", "-m", "move file out of agent-vault")
    c_mv = _git(repo, "rev-parse", "HEAD")
    t_mv = _git(repo, "rev-parse", "HEAD^{tree}")
    resolved_mv = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c_mv, t_mv, c_mv, main_head=c_mv)
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved_mv, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None

    # 4b. Non-plugins standalone dependency change (fleet-manager) invalidates agent-vault when listed in distributions.
    _stamp_installed_app(
        apps, "agent-vault", commit=c_mv, tree=t_mv,
        distributions={"agent-vault": {"version": "1.0.0"}, "fleet-manager": {"version": "1.0.0"}},
    )
    # 4b. Manager embeds fleet-manager/src/fleet_manager policy modules even when fleet-manager
    #     is absent from Manager's distributions receipt: changing target_policy.py must invalidate Manager.
    _stamp_installed_app(apps, "worktree-manager", commit=c1, tree=t1)
    assert reuse.installed_slot_if_reusable(
        apps / "worktree-manager", "worktree-manager",
        resolved=resolved_c2, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) == "1.0.0+source.deadbeef"

    (repo / "fleet-manager" / "src" / "fleet_manager" / "target_policy.py").write_text("POLICY = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "change standalone fleet-manager target policy")
    c_fm = _git(repo, "rev-parse", "HEAD")
    t_fm = _git(repo, "rev-parse", "HEAD^{tree}")
    resolved_fm = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c_fm, t_fm, c_fm, main_head=c_fm)
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved_fm, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None
    assert reuse.installed_slot_if_reusable(
        apps / "worktree-manager", "worktree-manager",
        resolved=resolved_fm, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None

    # 5. Test-only files under tools/ do NOT invalidate unchanged apps, while runtime tools/ and libs/ DO.
    tools_tests = repo / "tools" / "promotion_unit_tests"
    tools_tests.mkdir(parents=True)
    (tools_tests / "test_example.py").write_text("assert True\n", encoding="utf-8")
    (repo / "tools" / "test_standalone.py").write_text("assert True\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "add tools unit tests only")
    c_t = _git(repo, "rev-parse", "HEAD")
    t_t = _git(repo, "rev-parse", "HEAD^{tree}")
    resolved_t = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c_t, t_t, c_t, main_head=c_t)
    _stamp_installed_app(apps, "agent-vault", commit=c_fm, tree=t_fm)
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved_t, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) == "1.0.0+source.deadbeef"

    (repo / "tools" / "local_install_profile.py").write_text("P = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "change runtime tool script")
    c_rt = _git(repo, "rev-parse", "HEAD")
    t_rt = _git(repo, "rev-parse", "HEAD^{tree}")
    resolved_rt = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c_rt, t_rt, c_rt, main_head=c_rt)
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved_rt, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None

    # 6. Shared libs/ change invalidates cross-commit reuse for ALL apps.
    (repo / "libs" / "agent-procutil" / "lib.py").write_text("L = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "change shared lib")
    c3 = _git(repo, "rev-parse", "HEAD")
    t3 = _git(repo, "rev-parse", "HEAD^{tree}")
    resolved_c3 = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c3, t3, c3, main_head=c3)
    found_c3 = reuse.find_reusable_applications(
        apps, ("agent-vault", "agent-bridge", "agent-worktrees"),
        resolved=resolved_c3, extras={}, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    )
    assert found_c3 == {}


def test_unhealthy_mismatched_or_forced_slots_never_reuse_and_never_veto(tmp_path: Path) -> None:
    repo, c1, t1, _c2, _t2 = _init_repo(tmp_path)
    apps = tmp_path / "apps"
    resolved = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c1, t1, c1, main_head=c1)
    deadline = time.monotonic() + 30.0
    always_complete = lambda _r, _v, _h: True
    always_pub = lambda _s, _d: True

    # Incomplete slot (is_complete=False) -> returns None (never raises/vetoes).
    _stamp_installed_app(apps, "agent-vault", commit=c1, tree=t1)
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, deadline=deadline,
        is_complete_fn=lambda _r, _v, _h: False, publication_current_fn=always_pub,
    ) is None

    # Missing/stale published launcher -> returns None.
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=lambda _s, _d: False,
    ) is None

    # Same commit with mismatched source_tree -> rejected (never falls through to self-diff).
    bad_tree_resolved = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c1, "0" * 40, c1, main_head=c1)
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=bad_tree_resolved, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None

    # Extras mismatch -> returns None.
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, expected_extras=("gpu",), deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None

    # Marker environment mismatch (e.g., Python upgrade) -> returns None.
    diff_env = dict(reuse.current_marker_environment())
    diff_env["python_full_version"] = "3.99.0"
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, marker_env=diff_env, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None

    # Non-string extras element in damaged application.json -> returns None without TypeError.
    slot_dir = apps / "agent-vault" / "versions" / "1.0.0+source.deadbeef"
    app_json = slot_dir / "application.json"
    saved_app_json = app_json.read_text(encoding="utf-8")
    damaged = json.loads(saved_app_json)
    damaged["construction"]["extras"] = ["gpu", {}]
    app_json.write_text(json.dumps(damaged), encoding="utf-8")
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None
    app_json.write_text(saved_app_json, encoding="utf-8")

    # Missing .venv/pyvenv.cfg -> returns None.
    pyvenv = slot_dir / ".venv" / "pyvenv.cfg"
    pyvenv.unlink()
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None
    pyvenv.write_text("home = /usr/bin\n", encoding="utf-8")

    # Missing uv.lock -> returns None.
    uv_lock = slot_dir / "uv.lock"
    uv_lock.unlink()
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None
    uv_lock.write_text("version = 1\n", encoding="utf-8")

    # Missing declared entrypoint submodule (__main__.py) while __init__.py exists -> returns None.
    sp = (
        slot_dir / ".venv" / "Lib" / "site-packages"
        if os.name == "nt"
        else slot_dir / ".venv" / "lib" / "python3.12" / "site-packages"
    )
    entry_mod = sp / "agent_vault" / "__main__.py"
    entry_mod.unlink()
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None
    entry_mod.write_text("def main(): return 0\n", encoding="utf-8")

    # Missing installed package __init__.py -> returns None.
    pkg_init = sp / "agent_vault" / "__init__.py"
    pkg_init.unlink()
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None
    pkg_init.write_text("# pkg\n", encoding="utf-8")

    # Empty distributions receipt -> rejected (returns None).
    empty_dist = json.loads(saved_app_json)
    empty_dist["construction"]["wheel_inputs"]["distributions"] = {}
    app_json.write_text(json.dumps(empty_dist), encoding="utf-8")
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None
    app_json.write_text(saved_app_json, encoding="utf-8")

    # Linux systemd user unit present for retirement-eligible machine-gated plugin -> blocks reuse.
    fake_home = tmp_path / "linux-home"
    unit_dir = fake_home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    (unit_dir / "agent-vault.service").write_text("[Unit]\n", encoding="utf-8")
    assert reuse._has_linux_systemd_unit("agent-vault", home=fake_home, platform_name="linux") is True
    assert reuse._has_linux_systemd_unit("agent-vault", home=fake_home, platform_name="win32") is False

    # Empty interpreter binary (0 bytes) -> returns None.
    py_rel = Path(".venv/Scripts/python.exe") if os.name == "nt" else Path(".venv/bin/python")
    py_bin = slot_dir / py_rel
    py_bin.write_bytes(b"")
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None
    py_bin.write_bytes(b"python")
    if os.name != "nt":
        py_bin.chmod(0o644)
        assert reuse.installed_slot_if_reusable(
            apps / "agent-vault", "agent-vault",
            resolved=resolved, deadline=deadline,
            is_complete_fn=always_complete, publication_current_fn=always_pub,
        ) is None
        py_bin.chmod(0o755)

    # Presence of runtime-provider-roots.json -> conservatively falls back to full preparation.
    provider_roots_file = apps / "agent-vault" / "runtime-provider-roots.json"
    provider_roots_file.write_text('{"roots": ["extra-provider"]}\n', encoding="utf-8")
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None
    provider_roots_file.unlink()

    # Missing install-success.json -> returns None for non-Manager apps.
    (slot_dir / "install-success.json").unlink()
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, deadline=deadline,
        is_complete_fn=always_complete, publication_current_fn=always_pub,
    ) is None


def test_default_publication_checker_rejects_deleted_or_non_executable_slot_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types
    from worktree_manager import self_install

    repo, c1, t1, _c2, _t2 = _init_repo(tmp_path)
    apps = tmp_path / "apps"
    _stamp_installed_app(apps, "agent-vault", commit=c1, tree=t1)
    slot = apps / "agent-vault" / "versions" / "1.0.0+source.deadbeef"
    app_doc = json.loads((slot / "application.json").read_text(encoding="utf-8"))
    global_bin = tmp_path / "global-bin"
    global_bin.mkdir()
    shim = global_bin / "agent-vault.sh"
    shim.write_bytes(b"#!/bin/sh\nexec slot\n")

    class _FakeOwner:
        def _load(self, *_a: Any, **_kw: Any) -> _FakeOwner:
            return self

        def _global_replacements(self, _s: Path, _d: dict[str, Any], _g: Path | None) -> dict[Path, bytes]:
            return {shim: b"#!/bin/sh\nexec slot\n"}

    fake_owner = _FakeOwner()
    monkeypatch.setattr(self_install, "_runtime_installer", lambda: types.SimpleNamespace())
    monkeypatch.setitem(
        __import__("sys").modules, "runtime_application_install", fake_owner,
    )

    assert reuse._default_publication_current(slot, app_doc) is True

    # Deleting slot-local agent-vault.sh fails default publication check and blocks reuse.
    sh_launcher = slot / "agent-vault.sh"
    saved_sh = sh_launcher.read_bytes()
    sh_launcher.unlink()
    assert reuse._default_publication_current(slot, app_doc) is False
    resolved = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c1, t1, c1, main_head=c1)
    assert reuse.installed_slot_if_reusable(
        apps / "agent-vault", "agent-vault",
        resolved=resolved, deadline=time.monotonic() + 30.0,
        is_complete_fn=lambda _r, _v, _h: True,
    ) is None
    sh_launcher.write_bytes(saved_sh)
    if os.name != "nt":
        sh_launcher.chmod(0o644)
        assert reuse._default_publication_current(slot, app_doc) is False
        sh_launcher.chmod(0o755)
    assert reuse._default_publication_current(slot, app_doc) is True

    # Deleting callable entrypoint wrapper (agent-vault.py) also fails default publication check.
    py_launcher = slot / "agent-vault.py"
    saved_py = py_launcher.read_bytes()
    py_launcher.unlink()
    assert reuse._default_publication_current(slot, app_doc) is False
    py_launcher.write_bytes(saved_py)
    assert reuse._default_publication_current(slot, app_doc) is True

    if os.name == "nt":
        for suffix in (".cmd", ".ps1"):
            win_launcher = slot / f"agent-vault{suffix}"
            saved_win = win_launcher.read_bytes()
            win_launcher.unlink()
            assert reuse._default_publication_current(slot, app_doc) is False
            win_launcher.write_bytes(saved_win)
            assert reuse._default_publication_current(slot, app_doc) is True

    # CLI exclusion flags and unrecognized options disable reuse cleanly.
    assert reuse.parse_reuse_exclusions(["--force"]) == (False, frozenset())
    assert reuse.parse_reuse_exclusions(["--recreate-venv"]) == (False, frozenset())
    assert reuse.parse_reuse_exclusions(["--repair-engine", "foo"]) == (False, frozenset())
    assert reuse.parse_reuse_exclusions(["--bogus-unknown-flag"]) == (False, frozenset())
    assert reuse.parse_reuse_exclusions(["--force-runtime", "agent-vault"]) == (True, frozenset({"agent-vault"}))
    assert reuse.parse_reuse_exclusions(["--auto", "--no-anchor-sync"]) == (True, frozenset())


def test_append_skip_modules_merges_and_preserves_bare_skip() -> None:
    assert reuse.append_skip_modules(["--auto"], ["agent-vault"]) == ["--auto", "--skip-modules", "agent-vault"]
    assert reuse.append_skip_modules(
        ["--skip-modules", "agent-ssh", "--auto"], ["agent-ssh", "agent-vault"],
    ) == ["--skip-modules", "agent-ssh", "agent-vault", "--auto"]
    assert reuse.append_skip_modules(
        ["--skip-modules=agent-ssh", "--auto"], ["agent-ssh", "agent-vault"],
    ) == ["--skip-modules", "agent-ssh", "agent-vault", "--auto"]
    assert reuse.append_skip_modules(
        ["--skip-modules", "agent-a", "--auto", "--skip-modules", "agent-b"], ["agent-vault"],
    ) == ["--skip-modules", "agent-a", "--auto", "--skip-modules", "agent-b", "agent-vault"]
    assert reuse.append_skip_modules(["--skip-modules", "--auto"], ["agent-vault"]) == ["--skip-modules", "--auto"]


def test_manager_self_update_reuses_healthy_slot_without_prepare_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from worktree_manager import promoted_footprint, self_install

    repo, c1, t1, _c2, _t2 = _init_repo(tmp_path)
    apps = tmp_path / "apps"
    version = "1.0.0+source.deadbeef"
    root = _stamp_installed_app(apps, "worktree-manager", version=version, commit=c1, tree=t1)
    resolved = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c1, t1, c1, main_head=c1)

    @contextmanager
    def _fake_acquire(*_a: Any, **_kw: Any) -> Iterator[ResolvedSource]:
        yield resolved

    @contextmanager
    def _no_override(*_a: Any, **_kw: Any) -> Iterator[None]:
        yield None

    prepare_called = {"n": 0}

    def _fail_if_called(*_a: Any, **_kw: Any) -> Path:
        prepare_called["n"] += 1
        raise AssertionError("prepare_footprint must not run when Manager slot is reusable and binstubs are fresh")

    monkeypatch.setattr(runtime_application_update, "acquire", _fake_acquire)
    monkeypatch.setattr(runtime_application_update, "resolve_leased_promoted_override", _no_override)
    monkeypatch.setattr(runtime_application_update, "prepare_footprint", _fail_if_called)
    monkeypatch.setattr(runtime_application_update, "preparer", lambda: tmp_path / "prep.py")
    monkeypatch.setattr(promoted_footprint, "validate_promoted_commit", lambda *_a, **_kw: None)
    monkeypatch.setattr(self_install, "_binstubs_are_stale", lambda **_kw: False)
    monkeypatch.setattr(reuse, "_default_is_complete", lambda _r, _v, _h: True)

    res = runtime_application_update.update(root, repo=str(repo), ref="main", dry_run=False)
    assert res.action == "already-current"
    assert res.version == version
    assert prepare_called["n"] == 0


def test_run_update_steps_skips_engine_reinstall_when_all_runtimes_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import engine_client, self_install

    engine_calls: list[list[str]] = []

    def _fake_passthrough(_project: Any, argv: list[str], **_kw: Any) -> int:
        engine_calls.append(list(argv))
        return 0

    class _FakeRun:
        def child_environment(self, env: dict[str, str] | None) -> dict[str, str]:
            return dict(env or {})

        def self_update_phase(self) -> Any:
            from contextlib import nullcontext
            return nullcontext()

        def say(self, *_a: Any, **_kw: Any) -> None:
            pass

        def record_self_update(self, *_a: Any, **_kw: Any) -> None:
            pass

        def record_engine_error(self, *_a: Any, **_kw: Any) -> None:
            pass

    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *_a, **_kw: True)
    monkeypatch.setattr(update_orchestration, "reconcile_post_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(update_orchestration, "_converge_supplementary", lambda *_a, **_kw: None)
    monkeypatch.setattr(engine_client, "run_engine_passthrough", _fake_passthrough)
    monkeypatch.setattr(
        self_install, "self_update",
        lambda **_kw: self_install.SelfUpdateResult(action="already-current", previous="1.0", version="1.0"),
    )

    # 1. With --auto --no-anchor-sync: still runs prune and integration while preserving forwarded flags.
    monkeypatch.setattr(
        runtime_source_update, "prepare_suite",
        lambda *_a, **_kw: runtime_source_update.PreparedSuite(
            ["--auto", "--no-anchor-sync"], ["agent-worktrees"], all_runtimes_current=True,
        ),
    )
    rc = update_orchestration.run_update_steps(["--auto", "--no-anchor-sync"], _FakeRun(), version="1.0")  # type: ignore[arg-type]
    assert rc == 0
    assert engine_calls == [
        ["update", "--no-manager", "--auto", "--no-anchor-sync", "--phase", "prune"],
        ["update", "--no-manager", "--auto", "--no-anchor-sync", "--phase", "integration"],
    ]

    # 2. Without --no-anchor-sync / --no-prune-pivots: runs anchors, prune, and integration.
    engine_calls.clear()
    monkeypatch.setattr(
        runtime_source_update, "prepare_suite",
        lambda *_a, **_kw: runtime_source_update.PreparedSuite(
            [], ["agent-worktrees"], all_runtimes_current=True,
        ),
    )
    rc = update_orchestration.run_update_steps([], _FakeRun(), version="1.0")  # type: ignore[arg-type]
    assert rc == 0
    assert engine_calls == [
        ["update", "--no-manager", "--phase", "anchors"],
        ["update", "--no-manager", "--phase", "prune"],
        ["update", "--no-manager", "--phase", "integration"],
    ]

    # 3. Failure in integration stage propagates non-zero exit code.
    engine_calls.clear()
    monkeypatch.setattr(
        engine_client, "run_engine_passthrough",
        lambda _p, argv, **_kw: 7 if argv[-1] == "integration" else 0,
    )
    rc = update_orchestration.run_update_steps(["--no-anchor-sync", "--no-prune-pivots"], _FakeRun(), version="1.0")  # type: ignore[arg-type]
    assert rc == 7

    # 4. Reused agent-bridge slot runs reconcile_reused_bridge on both no-op and incremental paths,
    #    and propagates non-zero exit codes without running post-runtime stages on no-op failure.
    bridge_calls: list[Path] = []
    bridge_slot = Path("/fake/apps/agent-bridge/versions/1.0.0+source.deadbeef")

    def _record_bridge(slot: Path, **_kw: Any) -> reuse.BridgeReconcileResult:
        bridge_calls.append(slot)
        return reuse.BridgeReconcileResult(0)

    monkeypatch.setattr(engine_client, "run_engine_passthrough", _fake_passthrough)
    monkeypatch.setattr(reuse, "reconcile_reused_bridge", _record_bridge)
    engine_calls.clear()
    monkeypatch.setattr(
        runtime_source_update, "prepare_suite",
        lambda *_a, **_kw: runtime_source_update.PreparedSuite(
            ["--no-anchor-sync", "--no-prune-pivots"], ["agent-worktrees"],
            all_runtimes_current=True, reused_bridge_slot=bridge_slot,
        ),
    )
    rc = update_orchestration.run_update_steps(["--no-anchor-sync", "--no-prune-pivots"], _FakeRun(), version="1.0")  # type: ignore[arg-type]
    assert rc == 0
    assert bridge_calls == [bridge_slot]
    assert engine_calls == [
        ["update", "--no-manager", "--no-anchor-sync", "--no-prune-pivots", "--phase", "integration"],
    ]

    # 4b. Failure in reconcile_reused_bridge aborts before post-runtime phases, preserves detail, and returns non-zero.
    engine_calls.clear()
    recorded_errors: list[str] = []

    class _CapturingRun(_FakeRun):
        def record_engine_error(self, message: str, **_kw: Any) -> None:
            recorded_errors.append(message)

    monkeypatch.setattr(
        reuse, "reconcile_reused_bridge",
        lambda _slot, **_kw: reuse.BridgeReconcileResult(9, "timed out after 180s"),
    )
    rc = update_orchestration.run_update_steps(["--no-anchor-sync", "--no-prune-pivots"], _CapturingRun(), version="1.0")  # type: ignore[arg-type]
    assert rc == 9
    assert engine_calls == []
    assert any("timed out after 180s" in msg for msg in recorded_errors)

    # 4c. On an incremental update where the engine fails (e.g., unrelated integration failure),
    #     reused Bridge reconciliation still runs while preserving the original engine failure code.
    bridge_calls.clear()
    monkeypatch.setattr(engine_client, "run_engine_passthrough", lambda *_a, **_kw: 5)
    monkeypatch.setattr(reuse, "reconcile_reused_bridge", _record_bridge)
    monkeypatch.setattr(
        runtime_source_update, "prepare_suite",
        lambda *_a, **_kw: runtime_source_update.PreparedSuite(
            ["--auto"], ["agent-worktrees"],
            all_runtimes_current=False, reused_bridge_slot=bridge_slot,
        ),
    )
    rc = update_orchestration.run_update_steps(["--auto"], _CapturingRun(), version="1.0")  # type: ignore[arg-type]
    assert rc == 5
    assert bridge_calls == [bridge_slot]


def test_run_pinned_self_update_consumes_suite_prepared_manager_reuse_and_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import promoted_footprint, self_install

    monkeypatch.delenv(promoted_footprint.OVERRIDE_ENV, raising=False)
    monkeypatch.setattr(self_install, "default_root", lambda: tmp_path / "apps" / "worktree-manager")

    # 1. Manager already current: short-circuits without invoking self_update or install_prepared_footprint.
    monkeypatch.setattr(
        runtime_application_update, "install_prepared_footprint",
        lambda *_a, **_kw: pytest.fail("must not install when manager_already_current=True"),
    )
    prepared_current = runtime_source_update.PreparedSuite(
        ["--runtime-sources", "{}"], manager_already_current=True,
    )
    res_cur = update_orchestration._run_pinned_self_update(
        prepared_current, version="1.0.0", fresh_manager=False,
        self_update_fn=self_install.self_update, result_cls=self_install.SelfUpdateResult,
    )
    assert res_cur.action == "already-current"
    assert res_cur.version == "1.0.0"

    # 2. Manager prepared on suite checkout: routes directly to install_prepared_footprint with its deadline.
    fp_path = tmp_path / "manager-footprint" / "footprint"
    captured: dict[str, Any] = {}

    def _fake_install_fp(
        root: Path, footprint: Path, *, expected_commit: str, expected_tree: str,
        dry_run: bool = False, deadline: float | None = None,
    ) -> self_install.SelfUpdateResult:
        captured.update(
            root=root, footprint=footprint, commit=expected_commit, tree=expected_tree,
            dry_run=dry_run, deadline=deadline,
        )
        return self_install.SelfUpdateResult(action="updated", previous="1.0.0", version="1.0.1")

    monkeypatch.setattr(runtime_application_update, "install_prepared_footprint", _fake_install_fp)
    prepared_batch = runtime_source_update.PreparedSuite(
        ["--runtime-sources", "{}"],
        manager_prepared_footprint=(fp_path, "a" * 40, "b" * 40, 2800.0),
    )
    res_upd = update_orchestration._run_pinned_self_update(
        prepared_batch, version="1.0.0", fresh_manager=False,
        self_update_fn=self_install.self_update, result_cls=self_install.SelfUpdateResult,
    )
    assert res_upd.action == "updated"
    assert res_upd.version == "1.0.1"
    assert captured == {
        "root": (tmp_path / "apps" / "worktree-manager").resolve(),
        "footprint": fp_path,
        "commit": "a" * 40,
        "tree": "b" * 40,
        "dry_run": False,
        "deadline": 2800.0,
    }

    # 3. Manager preparation error recorded in suite: returns error immediately without re-running self_update.
    prepared_err = runtime_source_update.PreparedSuite(
        ["--runtime-sources", "{}"],
        manager_preparation_error="Manager application update failed: timed out",
    )
    res_err = update_orchestration._run_pinned_self_update(
        prepared_err, version="1.0.0", fresh_manager=False,
        self_update_fn=self_install.self_update, result_cls=self_install.SelfUpdateResult,
    )
    assert res_err.action == "error"
    assert res_err.reason == "Manager application update failed: timed out"


def test_prepare_suite_include_manager_deduplicates_unchanged_and_changed_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from worktree_manager import engine_client, main_marketplace, promoted_footprint, self_install

    repo, c1, t1, c2, t2 = _init_repo(tmp_path)
    (repo / "worktree-manager" / "mod.py").write_text("V = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "change worktree-manager too")
    c3 = _git(repo, "rev-parse", "HEAD")
    t3 = _git(repo, "rev-parse", "HEAD^{tree}")

    apps = tmp_path / "apps"
    wm_root = _stamp_installed_app(apps, "worktree-manager", commit=c1, tree=t1)
    for comp in ("agent-vault", "agent-bridge", "agent-worktrees"):
        _stamp_installed_app(apps, comp, commit=c1, tree=t1)

    inventory: dict[str, Any] = {
        "contract": 1,
        "entries": [
            {
                "id": comp, "title": comp, "kind": "universal",
                "enabled": "enabled", "installed": True, "payload": "1.0.0",
                "selected": "1.0.0", "running": "1.0.0", "source": "main",
                "updatable": True, "limitation": "",
            }
            for comp in ("agent-vault", "agent-bridge", "agent-worktrees")
        ],
        "runtime_sources": {
            "schema": runtime_source_update.SCHEMA,
            "version": runtime_source_update.CONTRACT,
            "application_footprint_targeting": 1,
            "application_profiles": {},
        },
    }
    prepared_calls: list[tuple[tuple[str, ...], float]] = []
    manager_fp_calls: list[tuple[str, float, Path | None]] = []

    def _fake_prepare_apps(
        _tool: Path, _resolved: ResolvedSource, names: tuple[str, ...], output: Path, *,
        deadline: float, **_kw: Any,
    ) -> dict[str, Path]:
        prepared_calls.append((names, deadline))
        return {name: output / name / "snapshot" for name in names}

    def _fake_prepare_fp(
        _tool: Path, resolved: ResolvedSource, output: Path, *,
        deadline: float, reuse_root: Path | None = None, **_kw: Any,
    ) -> Path:
        manager_fp_calls.append((resolved.commit, deadline, reuse_root))
        (output / "footprint").mkdir(parents=True)
        return output / "footprint"

    @contextmanager
    def _no_override(*_a: Any, **_kw: Any) -> Iterator[None]:
        yield None

    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(runtime_source_update, "configured_source", lambda: RuntimeSource("main", repo=str(repo)))
    monkeypatch.setattr(runtime_source_update, "_on_profile_new_footprint", lambda: True)
    monkeypatch.setattr(runtime_source_update, "default_root", lambda: wm_root)
    monkeypatch.setattr(runtime_source_update, "_preparer", lambda: tmp_path / "prep.py")
    monkeypatch.setattr(runtime_source_update, "resolve_leased_promoted_override", _no_override)
    monkeypatch.setattr(runtime_source_update, "prepare_applications", _fake_prepare_apps)
    monkeypatch.setattr(runtime_source_update, "prepare_footprint", _fake_prepare_fp)
    monkeypatch.setattr(engine_client, "engine_base_command", lambda: ["agent-worktrees"])
    monkeypatch.setattr(engine_client, "installed_engine_command", lambda _env: ["agent-worktrees"])
    monkeypatch.setattr(engine_client, "run_json", lambda *_a, **_kw: inventory)
    monkeypatch.setattr(main_marketplace, "has_interrupted_mirror", lambda: False)
    monkeypatch.setattr(main_marketplace, "sync_main_marketplace", lambda *_a, **_kw: tmp_path / "mp")
    monkeypatch.setattr(promoted_footprint, "validate_promoted_commit", lambda *_a, **_kw: None)
    monkeypatch.setattr(self_install, "manager_repo", lambda _r=None: str(repo))
    monkeypatch.setattr(self_install, "manager_ref", lambda _r=None: "main")
    monkeypatch.setattr(self_install, "_binstubs_are_stale", lambda **_kw: False)
    monkeypatch.setattr(reuse, "_default_is_complete", lambda _r, _v, _h: True)
    monkeypatch.setattr(reuse, "_default_publication_current", lambda _s, _d: True)

    expected_suite_deadline = clock[0] + runtime_source_update._preparation_budget_seconds(3)

    # 1. Manager unchanged (c1 -> c2): manager_already_current=True, prepare_footprint skipped.
    resolved_c2 = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c2, t2, c2, main_head=c2)
    suite_unchanged = runtime_source_update.prepare_suite(
        None, ["--auto"], runtime_source=resolved_c2, include_manager=True,
    )
    assert suite_unchanged.manager_already_current is True
    assert suite_unchanged.manager_prepared_footprint is None
    assert suite_unchanged.manager_preparation_error is None
    assert suite_unchanged.verified_inventory == inventory
    assert prepared_calls == [(("agent-bridge", "agent-worktrees"), expected_suite_deadline)]
    assert manager_fp_calls == []

    # 2. Manager changed (c1 -> c3): managed runtimes keep their FULL deadline while Manager prepares
    #    on the same resolved checkout under its separate MANAGER_SELF_UPDATE_BUDGET_S and receives reuse_root.
    apps_reuse_dir = wm_root / "runtime-sources" / "applications"
    apps_reuse_dir.mkdir(parents=True, exist_ok=True)
    prepared_calls.clear()
    resolved_c3 = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c3, t3, c3, main_head=c3)
    suite_changed = runtime_source_update.prepare_suite(
        None, ["--auto"], runtime_source=resolved_c3, include_manager=True,
    )
    assert suite_changed.manager_already_current is False
    assert suite_changed.manager_preparation_error is None
    assert suite_changed.manager_prepared_footprint is not None
    fp, commit, tree, mgr_dl = suite_changed.manager_prepared_footprint
    assert commit == c3 and tree == t3 and fp.name == "footprint"
    with suite_changed:
        assert fp.is_dir()
        assert not fp.resolve().is_relative_to(wm_root.resolve())
    assert not fp.exists()
    assert mgr_dl == clock[0] + runtime_application_update.MANAGER_SELF_UPDATE_BUDGET_S
    assert prepared_calls == [(("agent-bridge", "agent-worktrees"), expected_suite_deadline)]
    assert manager_fp_calls == [(c3, mgr_dl, apps_reuse_dir.resolve())]

    # 3. Pinned exact/stable suite selection must NOT hijack a Manager tracking floating main.
    for pinned_sel in (
        RuntimeSource("exact", repo=str(repo), ref=c3),
        RuntimeSource("stable", repo=str(repo), ref="v1.0.0"),
    ):
        prepared_calls.clear()
        manager_fp_calls.clear()
        monkeypatch.setattr(runtime_source_update, "configured_source", lambda sel=pinned_sel: sel)
        resolved_pinned = ResolvedSource(pinned_sel, repo, c3, t3, c3, main_head=c3)
        suite_pinned = runtime_source_update.prepare_suite(
            None, ["--auto"], runtime_source=resolved_pinned, include_manager=True,
        )
        assert suite_pinned.manager_already_current is False
        assert suite_pinned.manager_prepared_footprint is None
        assert suite_pinned.manager_preparation_error is None
        assert prepared_calls == [(("agent-bridge", "agent-worktrees"), expected_suite_deadline)]
        assert manager_fp_calls == []

    # 4. Manager-only preparation failure or timeout never blocks managed runtimes and records
    #    manager_preparation_error so self-update reports failure without re-spending its budget.
    monkeypatch.setattr(runtime_source_update, "configured_source", lambda: RuntimeSource("main", repo=str(repo)))
    for exc in (RuntimeError("Manager wheel missing"), subprocess.TimeoutExpired(["prep"], 1800.0)):
        prepared_calls.clear()
        monkeypatch.setattr(
            runtime_source_update, "prepare_footprint",
            lambda *_a, err=exc, **_kw: (_ for _ in ()).throw(err),
        )
        suite_fail = runtime_source_update.prepare_suite(
            None, ["--auto"], runtime_source=resolved_c3, include_manager=True,
        )
        assert suite_fail.manager_already_current is False
        assert suite_fail.manager_prepared_footprint is None
        assert suite_fail.manager_preparation_error is not None
        assert prepared_calls == [(("agent-bridge", "agent-worktrees"), expected_suite_deadline)]

    # 5. Manager-only provenance check runs AFTER managed preparation and under Manager's separate
    #    budget, so a slow/timed-out provenance check cannot expire the managed-runtime deadline.
    order: list[str] = []
    prepared_calls.clear()

    def _ordered_prepare_apps(
        _tool: Path, _resolved: ResolvedSource, names: tuple[str, ...], output: Path, *,
        deadline: float, **_kw: Any,
    ) -> dict[str, Path]:
        order.append("managed")
        assert clock[0] < deadline
        prepared_calls.append((names, deadline))
        return {name: output / name / "snapshot" for name in names}

    def _slow_provenance(_checkout: Path, _commit: str, *, deadline: float) -> None:
        order.append("manager-provenance")
        clock[0] = deadline + 5.0
        raise ValueError("provenance check timed out")

    monkeypatch.setattr(runtime_source_update, "prepare_applications", _ordered_prepare_apps)
    monkeypatch.setattr(promoted_footprint, "validate_promoted_commit", _slow_provenance)
    suite_prov_timeout = runtime_source_update.prepare_suite(
        None, ["--auto"], runtime_source=resolved_c3, include_manager=True,
    )
    assert order == ["managed", "manager-provenance"]
    assert suite_prov_timeout.manager_prepared_footprint is None
    assert suite_prov_timeout.manager_preparation_error is not None
    assert "provenance check timed out" in suite_prov_timeout.manager_preparation_error
    assert prepared_calls == [(("agent-bridge", "agent-worktrees"), expected_suite_deadline)]

    # 6. Acquisition-context exit validation covers both managed and Manager phases: advancing the
    #    clock past suite_prep_deadline during Manager preparation does not trigger exit-time expiry.
    from worktree_manager.runtime_source import SourceAcquisitionError

    clock[0] = 2000.0
    suite_dl_6 = clock[0] + runtime_source_update._preparation_budget_seconds(3)
    acq_exit_checked = {"ok": False}

    @contextmanager
    def _strict_acquire(_sel: Any, *, deadline: float, **_kw: Any) -> Iterator[ResolvedSource]:
        yield resolved_c3
        if time.monotonic() >= deadline:
            raise SourceAcquisitionError("Runtime source deadline expired on exit")
        acq_exit_checked["ok"] = True

    def _slow_prepare_apps(
        _tool: Path, _resolved: ResolvedSource, names: tuple[str, ...], output: Path, *,
        deadline: float, **_kw: Any,
    ) -> dict[str, Path]:
        clock[0] = deadline - 10.0
        return {name: output / name / "snapshot" for name in names}

    def _slow_manager_fp(
        _tool: Path, _resolved: ResolvedSource, output: Path, *, deadline: float, **_kw: Any,
    ) -> Path:
        clock[0] = suite_dl_6 + 300.0
        assert clock[0] < deadline
        return output / "footprint"

    monkeypatch.setattr(runtime_source_update, "_acquire_with_heartbeat", _strict_acquire)
    monkeypatch.setattr(runtime_source_update, "prepare_applications", _slow_prepare_apps)
    monkeypatch.setattr(promoted_footprint, "validate_promoted_commit", lambda *_a, **_kw: None)
    monkeypatch.setattr(runtime_source_update, "prepare_footprint", _slow_manager_fp)
    suite_exit_ok = runtime_source_update.prepare_suite(None, ["--auto"], include_manager=True)
    assert acq_exit_checked["ok"] is True
    assert suite_exit_ok.manager_prepared_footprint is not None
    assert suite_exit_ok.manager_preparation_error is None
    suite_exit_ok.close()

    # 6b. Recovered source from _heal_interrupted_mirror() also receives the full lifecycle deadline
    #     so recovery_stack.close() succeeds after managed + Manager work outlasts SUITE_PREPARATION_FLOOR_S.
    clock[0] = 3000.0
    acq_exit_checked["ok"] = False
    heal_sync_deadlines: list[float] = []
    inv_attempts = {"n": 0}

    def _flaky_inv(*_a: Any, **_kw: Any) -> dict[str, Any]:
        inv_attempts["n"] += 1
        if inv_attempts["n"] == 1:
            raise engine_client.EngineError("mirror interrupted")
        return inventory

    def _record_heal_sync(_resolved: ResolvedSource, *, deadline: float) -> Path:
        heal_sync_deadlines.append(deadline)
        return tmp_path / "mp"

    def _slow_recovered_manager_fp(
        _tool: Path, _resolved: ResolvedSource, output: Path, *, deadline: float, **_kw: Any,
    ) -> Path:
        clock[0] = 3000.0 + runtime_source_update.SUITE_PREPARATION_FLOOR_S + 500.0
        assert clock[0] < deadline
        return output / "footprint"

    monkeypatch.setattr(main_marketplace, "needs_mirror_recovery", lambda **_kw: True)
    monkeypatch.setattr(main_marketplace, "is_mirror_current", lambda _r: True)
    monkeypatch.setattr(main_marketplace, "sync_main_marketplace", _record_heal_sync)
    monkeypatch.setattr(engine_client, "run_json", _flaky_inv)
    monkeypatch.setattr(runtime_source_update, "prepare_footprint", _slow_recovered_manager_fp)
    suite_recovered_ok = runtime_source_update.prepare_suite(None, ["--auto"], include_manager=True)
    assert inv_attempts["n"] == 2
    assert heal_sync_deadlines == [3000.0 + runtime_source_update.SUITE_PREPARATION_FLOOR_S]
    assert acq_exit_checked["ok"] is True
    assert suite_recovered_ok.manager_prepared_footprint is not None
    assert suite_recovered_ok.manager_preparation_error is None
    suite_recovered_ok.close()


def test_reconcile_reused_bridge_invokes_slot_source_start_with_install_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import runtime_source_prepare

    repo, c1, t1, _c2, _t2 = _init_repo(tmp_path)
    apps = tmp_path / "apps"
    app_root = _stamp_installed_app(apps, "agent-bridge", commit=c1, tree=t1)
    slot = app_root / "versions" / "1.0.0+source.deadbeef"

    captured: dict[str, Any] = {}
    heartbeat_messages: list[str] = []

    class _FakeOp:
        def progress(self, msg: str, **_kw: Any) -> None:
            heartbeat_messages.append(msg)

    from update_telemetry import human as human_telemetry

    monkeypatch.setattr(human_telemetry, "current_operation", lambda: _FakeOp())

    def _fake_run(argv: list[str], **kwargs: Any) -> Any:
        captured["argv"] = list(argv)
        captured["env"] = dict(kwargs["env"])
        captured["timeout"] = kwargs["timeout"]
        time.sleep(0.06)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", _fake_run)
    res = reuse.reconcile_reused_bridge(
        slot, environment={"PYTHONPATH": "/bad", "KEEP": "1"}, heartbeat_interval_s=0.02,
    )
    assert res == reuse.BridgeReconcileResult(0, None)
    assert captured["argv"][-1] == "__source-start"
    assert captured["argv"][-2] == str(slot / "agent-bridge.py")
    assert captured["env"]["AGENT_BRIDGE_INSTALL_DIR"] == str(app_root)
    assert "PYTHONPATH" not in captured["env"]
    assert captured["env"]["KEEP"] == "1"
    assert any("reconcile-reused-bridge starting" in m for m in heartbeat_messages)
    assert any("reconcile-reused-bridge still working" in m for m in heartbeat_messages)

    # Timeout and launch OSError preserve exception details in diagnostics.
    def _raise_timeout(argv: list[str], **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired(argv, 15.0)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    res_to = reuse.reconcile_reused_bridge(slot, timeout=15.0, heartbeat_interval_s=0.0)
    assert res_to.returncode == 1
    assert res_to.detail is not None and "timed out after 15s" in res_to.detail

    def _raise_oserror(_argv: list[str], **_kw: Any) -> Any:
        raise OSError("permission denied")

    monkeypatch.setattr(subprocess, "run", _raise_oserror)
    res_err = reuse.reconcile_reused_bridge(slot, heartbeat_interval_s=0.0)
    assert res_err.returncode == 1
    assert res_err.detail is not None and "launch failed" in res_err.detail and "permission denied" in res_err.detail
    del runtime_source_prepare

    # Selector drift fails closed without launching subprocess.
    (app_root / "current-version").write_text("9.9.9\n", encoding="utf-8")
    res_drift = reuse.reconcile_reused_bridge(slot)
    assert res_drift.returncode == 1
    assert res_drift.detail is not None and "changed before reconciliation" in res_drift.detail


def test_prepare_suite_skips_unchanged_apps_on_incremental_and_noop_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from worktree_manager import engine_client, main_marketplace

    repo, c1, t1, c2, t2 = _init_repo(tmp_path)
    apps = tmp_path / "apps"
    wm_root = _stamp_installed_app(apps, "worktree-manager", commit=c1, tree=t1)
    for comp in ("agent-vault", "agent-bridge", "agent-worktrees"):
        _stamp_installed_app(apps, comp, commit=c1, tree=t1)

    inventory: dict[str, Any] = {
        "contract": 1,
        "entries": [
            {
                "id": comp, "title": comp, "kind": "universal",
                "enabled": "enabled", "installed": True, "payload": "1.0.0",
                "selected": "1.0.0", "running": "1.0.0", "source": "main",
                "updatable": True, "limitation": "",
            }
            for comp in ("agent-vault", "agent-bridge", "agent-worktrees")
        ],
        "runtime_sources": {
            "schema": runtime_source_update.SCHEMA,
            "version": runtime_source_update.CONTRACT,
            "application_footprint_targeting": 1,
            "application_profiles": {},
        },
    }
    prepared_calls: list[tuple[str, ...]] = []
    synced_commits: list[str] = []

    def _fake_prepare_apps(
        _tool: Path, _resolved: ResolvedSource, names: tuple[str, ...], output: Path, **_kw: Any,
    ) -> dict[str, Path]:
        prepared_calls.append(names)
        return {name: output / name / "snapshot" for name in names}

    @contextmanager
    def _no_override(*_a: Any, **_kw: Any) -> Iterator[None]:
        yield None

    def _fake_sync_marketplace(resolved: ResolvedSource, **_kw: Any) -> Path:
        synced_commits.append(resolved.commit)
        return tmp_path / "mp"

    monkeypatch.setattr(runtime_source_update, "configured_source", lambda: RuntimeSource("main", repo=str(repo)))
    monkeypatch.setattr(runtime_source_update, "_on_profile_new_footprint", lambda: True)
    monkeypatch.setattr(runtime_source_update, "default_root", lambda: wm_root)
    monkeypatch.setattr(runtime_source_update, "_preparer", lambda: tmp_path / "prep.py")
    monkeypatch.setattr(runtime_source_update, "resolve_leased_promoted_override", _no_override)
    monkeypatch.setattr(runtime_source_update, "prepare_applications", _fake_prepare_apps)
    monkeypatch.setattr(engine_client, "engine_base_command", lambda: ["agent-worktrees"])
    monkeypatch.setattr(engine_client, "installed_engine_command", lambda _env: ["agent-worktrees"])
    monkeypatch.setattr(engine_client, "run_json", lambda *_a, **_kw: inventory)
    monkeypatch.setattr(main_marketplace, "needs_mirror_recovery", lambda *_a, **_kw: False)
    monkeypatch.setattr(main_marketplace, "sync_main_marketplace", _fake_sync_marketplace)
    monkeypatch.setattr(reuse, "_default_is_complete", lambda _r, _v, _h: True)
    monkeypatch.setattr(reuse, "_default_publication_current", lambda _s, _d: True)

    # 1. Incremental update (c1 -> c2, only agent-bridge changed): prepares ONLY agent-bridge & agent-worktrees,
    #    skips agent-vault via --skip-modules.
    resolved_c2 = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c2, t2, c2, main_head=c2)
    suite_inc = runtime_source_update.prepare_suite(None, ["--auto"], runtime_source=resolved_c2)
    assert suite_inc.all_runtimes_current is False
    assert prepared_calls == [("agent-bridge", "agent-worktrees")]
    assert "--skip-modules" in suite_inc.arguments and "agent-vault" in suite_inc.arguments
    assert synced_commits == [c2]

    # 2. No-op update (c1 -> c1) when only universal/reusable apps are in inventory:
    #    zero prepare_applications calls, all_runtimes_current=True, main-marketplace still synced.
    inventory_no_bridge = {
        **inventory,
        "entries": [row for row in inventory["entries"] if row["id"] != "agent-bridge"],
    }
    monkeypatch.setattr(engine_client, "run_json", lambda *_a, **_kw: inventory_no_bridge)
    prepared_calls.clear()
    synced_commits.clear()
    resolved_c1 = ResolvedSource(RuntimeSource("main", repo=str(repo)), repo, c1, t1, c1, main_head=c1)
    suite_noop = runtime_source_update.prepare_suite(None, ["--auto", "--no-anchor-sync"], runtime_source=resolved_c1)
    assert suite_noop.all_runtimes_current is True
    assert prepared_calls == []
    assert synced_commits == [c1]

    # 2b. When agent-bridge is in inventory on a no-op commit, ALL 3 apps (including Bridge)
    #     are reusable, prepare_applications is skipped, and reused_bridge_slot is recorded.
    monkeypatch.setattr(engine_client, "run_json", lambda *_a, **_kw: inventory)
    prepared_calls.clear()
    suite_with_bridge = runtime_source_update.prepare_suite(None, ["--auto"], runtime_source=resolved_c1)
    assert suite_with_bridge.all_runtimes_current is True
    assert suite_with_bridge.reused_bridge_slot == (
        apps / "agent-bridge" / "versions" / "1.0.0+source.deadbeef"
    )
    assert prepared_calls == []

    # 2c. Global launchers always export WORKTREE_MANAGER_ROOT pointing at the canonical
    #     profile root (~/.copilot-extensions/apps/worktree-manager); reuse MUST stay enabled.
    fake_home = tmp_path / "canonical-home"
    canonical_apps = fake_home / ".copilot-extensions" / "apps"
    canonical_wm = _stamp_installed_app(canonical_apps, "worktree-manager", commit=c1, tree=t1)
    for comp in ("agent-vault", "agent-bridge", "agent-worktrees"):
        _stamp_installed_app(canonical_apps, comp, commit=c1, tree=t1)
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(runtime_source_update, "default_root", lambda: canonical_wm)
    prepared_calls.clear()
    suite_canonical_env = runtime_source_update.prepare_suite(
        None, ["--auto"],
        environment={"WORKTREE_MANAGER_ROOT": str(canonical_wm)},
        runtime_source=resolved_c1,
    )
    assert suite_canonical_env.all_runtimes_current is True
    assert prepared_calls == []
    monkeypatch.setattr(runtime_source_update, "default_root", lambda: wm_root)

    # 3. With --force: disables reuse and prepares ALL 3 apps.
    prepared_calls.clear()
    suite_force = runtime_source_update.prepare_suite(None, ["--force"], runtime_source=resolved_c1)
    assert suite_force.all_runtimes_current is False
    assert prepared_calls == [("agent-bridge", "agent-vault", "agent-worktrees")]

    # 4. With unknown --force-runtime or unknown flag: disables reuse so engine validates them.
    for bad_args in (["--force-runtime", "nonexistent"], ["--unknown-option"]):
        prepared_calls.clear()
        suite_bad = runtime_source_update.prepare_suite(None, bad_args, runtime_source=resolved_c1)
        assert suite_bad.all_runtimes_current is False
        assert prepared_calls == [("agent-bridge", "agent-vault", "agent-worktrees")]

    # 5. With WORKTREE_MANAGER_ROOT or explicit COPILOT_EXTENSIONS_CONTEXT in supplied
    #    environment mapping (even when absent from os.environ): disables shared-slot reuse.
    for env_override in (
        {"WORKTREE_MANAGER_ROOT": str(wm_root)},
        {"COPILOT_EXTENSIONS_CONTEXT": "isolated-cell"},
    ):
        prepared_calls.clear()
        suite_override = runtime_source_update.prepare_suite(
            None, ["--auto"],
            environment=env_override,
            runtime_source=resolved_c1,
        )
        assert suite_override.all_runtimes_current is False
        assert prepared_calls == [("agent-bridge", "agent-vault", "agent-worktrees")]

    # 6. Application-only exact-source no-op without payload_marketplace retains agent-worktrees
    #    in --runtime-sources for post-runtime integration while still skipping unchanged apps.
    monkeypatch.setattr(
        runtime_source_update, "configured_source",
        lambda: RuntimeSource("exact", repo=str(repo), ref=c1),
    )
    monkeypatch.setattr(engine_client, "run_json", lambda *_a, **_kw: inventory_no_bridge)
    prepared_calls.clear()
    resolved_exact = ResolvedSource(RuntimeSource("exact", repo=str(repo), ref=c1), repo, c1, t1, c1, main_head=c1)
    suite_exact = runtime_source_update.prepare_suite(None, ["--auto"], runtime_source=resolved_exact)
    assert suite_exact.all_runtimes_current is False
    assert suite_exact.payload_marketplace is None
    assert prepared_calls == [("agent-worktrees",)]
    assert "--skip-modules" in suite_exact.arguments and "agent-vault" in suite_exact.arguments
    assert "--runtime-sources" in suite_exact.arguments

