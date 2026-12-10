"""Focused tests for legacy-footprint forwarding shims and E9 app-footprint updates."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import application_footprints as footprints
from worktree_manager import footprint_follow as follow
from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_shims as shims
from worktree_manager import runtime_source_update
from worktree_manager.runtime_source_config import RuntimeSource


def _seed_new_app(home: Path, app: str, version: str) -> Path:
    app_root = home / ".copilot-extensions" / "apps" / app
    slot = app_root / "versions" / version
    slot.mkdir(parents=True, exist_ok=True)
    (app_root / "current-version").write_text(version + "\n", encoding="utf-8")
    (slot / f"{app}.ps1").write_text("Write-Output 'new-ps1'\n", encoding="utf-8")
    (slot / f"{app}.sh").write_text("#!/bin/sh\necho new-sh\n", encoding="utf-8")
    (slot / f"{app}.cmd").write_text("@echo off\r\necho new-cmd\r\n", encoding="utf-8")
    py = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("# fake python\n", encoding="utf-8")
    if os.name != "nt":
        (slot / f"{app}.sh").chmod(0o755)
        py.chmod(0o755)
    return slot


def _set_selector(home: Path, value: str) -> None:
    path = home / ".copilot-extensions" / "install-footprint"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n", encoding="utf-8")


def test_selector_gate_never_overwrites_live_legacy_runtime(tmp_path: Path) -> None:
    _set_selector(tmp_path, "legacy")
    _seed_new_app(tmp_path, "worktree-manager", "0.9.17-dev1")
    legacy_slot = tmp_path / ".worktree-manager" / "versions" / "0.9.16-dev1"
    legacy_slot.mkdir(parents=True)
    legacy_ps1 = legacy_slot / "worktree-manager.ps1"
    legacy_ps1.write_text("# live legacy launcher\n", encoding="utf-8")

    result = shims.install(tmp_path)

    assert result == {"status": "skipped", "reason": "selector-not-new", "installed": 0}
    assert legacy_ps1.read_text(encoding="utf-8") == "# live legacy launcher\n"
    assert not shims.ledger_path(tmp_path).exists()


def test_flag_and_env_opt_out_skip_shims(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_selector(tmp_path, "new")
    _seed_new_app(tmp_path, "worktree-manager", "0.9.17-dev1")

    assert shims.install(tmp_path, enabled=False)["reason"] == "disabled"
    assert not shims.ledger_path(tmp_path).exists()

    monkeypatch.setenv(shims.OPT_OUT_ENV, "0")
    assert shims.install(tmp_path)["reason"] == "disabled"
    assert not shims.ledger_path(tmp_path).exists()

    args = migration._parser().parse_args(["migrate", "--apply", "--no-legacy-shims"])
    assert args.no_legacy_shims is True
    assert "--no-legacy-shims" in migration._runner_arguments(args, "sess-1")


def test_install_idempotence_and_byte_identical_rollback(tmp_path: Path) -> None:
    _set_selector(tmp_path, "new")
    _seed_new_app(tmp_path, "worktree-manager", "0.9.17-dev1")
    _seed_new_app(tmp_path, "agent-worktrees", "0.9.17-dev1")

    # Pre-existing legacy files (including a stale ~/.local/bin door referencing 0.9.16-dev1)
    legacy_bin = tmp_path / ".local" / "bin"
    legacy_bin.mkdir(parents=True)
    stale_door = legacy_bin / "worktree-manager.ps1"
    stale_bytes = b"& '$env:USERPROFILE\\.worktree-manager\\versions\\0.9.16-dev1\\worktree-manager.ps1' @args\r\n"
    stale_door.write_bytes(stale_bytes)

    # Already-new ~/.local/bin door must stay untouched
    new_door = legacy_bin / "agent-worktrees.ps1"
    new_door_bytes = b"# .copilot-extensions\\apps\\agent-worktrees\\versions\\0.9.17-dev1\r\n"
    new_door.write_bytes(new_door_bytes)

    # Existing legacy resolve-runtime (non-follow-aware) should be shimmed and backed up
    aw_bin = tmp_path / ".agent-worktrees" / "bin"
    aw_bin.mkdir(parents=True)
    legacy_rr = aw_bin / "resolve-runtime.ps1"
    legacy_rr_bytes = b"# original legacy resolve-runtime\r\n"
    legacy_rr.write_bytes(legacy_rr_bytes)

    first = shims.install(tmp_path)
    assert first["status"] == "installed"
    assert first["installed"] > 0

    # Shims cover referenced missing slot 0.9.16-dev1, stale door, and resolve-runtime
    missing_slot_ps1 = tmp_path / ".worktree-manager" / "versions" / "0.9.16-dev1" / "worktree-manager.ps1"
    assert missing_slot_ps1.is_file()
    assert shims.is_shim_bytes(missing_slot_ps1.read_bytes())
    assert shims.is_shim_bytes(stale_door.read_bytes())
    assert shims.is_shim_bytes(legacy_rr.read_bytes())
    # Already-new door was NOT overwritten
    assert new_door.read_bytes() == new_door_bytes

    # Second install is idempotent and does not clobber original backups
    ledger_before = json.loads(shims.ledger_path(tmp_path).read_text(encoding="utf-8"))
    second = shims.install(tmp_path)
    assert second["status"] == "installed"
    ledger_after = json.loads(shims.ledger_path(tmp_path).read_text(encoding="utf-8"))
    assert ledger_after == ledger_before

    # Rollback removes newly-created shims and restores overwritten files byte-for-byte
    removed = shims.remove(tmp_path)
    assert removed["status"] == "removed"
    assert stale_door.read_bytes() == stale_bytes
    assert legacy_rr.read_bytes() == legacy_rr_bytes
    assert new_door.read_bytes() == new_door_bytes
    assert not missing_slot_ps1.exists()
    assert not shims.ledger_path(tmp_path).exists()
    assert not shims.backup_dir(tmp_path).exists()


def test_preserves_existing_follow_aware_resolve_runtime(tmp_path: Path) -> None:
    _set_selector(tmp_path, "new")
    _seed_new_app(tmp_path, "agent-worktrees", "0.9.17-dev1")
    aw_bin = tmp_path / ".agent-worktrees" / "bin"
    aw_bin.mkdir(parents=True)
    rr_ps1 = aw_bin / "resolve-runtime.ps1"
    follow_bytes = f"# {follow.MARKER}\n# real follow-aware resolver\n".encode()
    rr_ps1.write_bytes(follow_bytes)

    shims.install(tmp_path)

    assert rr_ps1.read_bytes() == follow_bytes


def test_real_consumer_legacy_path_and_env_reaches_new_runtime(tmp_path: Path) -> None:
    """Real subprocess: pre-switch env + legacy version path reaches the new slot."""
    _set_selector(tmp_path, "new")
    slot = _seed_new_app(tmp_path, "worktree-manager", "0.9.17-dev1")
    _seed_new_app(tmp_path, "agent-worktrees", "0.9.17-dev1")

    # Seed a stale ~/.local/bin door pointing at legacy 0.9.16-dev1
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "worktree-manager.ps1").write_text(
        "& \"$env:USERPROFILE\\.worktree-manager\\versions\\0.9.16-dev1\\worktree-manager.ps1\" @args\n",
        encoding="utf-8",
    )

    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            pytest.skip("PowerShell not available")
        (slot / "worktree-manager.ps1").write_text(
            "Write-Output \"ROOT=$env:WORKTREE_MANAGER_ROOT\"\n"
            "Write-Output \"ENGINE=$env:WORKTREE_MANAGER_ENGINE_ARGV\"\n"
            "Write-Output \"ARGS=$($args -join ',')\"\n"
            "exit 7\n",
            encoding="utf-8",
        )
        shims.install(tmp_path)
        legacy_slot_ps1 = (
            tmp_path / ".worktree-manager" / "versions" / "0.9.16-dev1" / "worktree-manager.ps1"
        )
        env = {
            **os.environ,
            "USERPROFILE": str(tmp_path),
            "HOME": str(tmp_path),
            "WORKTREE_MANAGER_ROOT": str(tmp_path / ".worktree-manager"),
            "WORKTREE_MANAGER_ENGINE_ARGV": str(
                tmp_path / ".agent-worktrees" / "versions" / "0.1" / "python.exe"
            ),
        }
        proc = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(legacy_slot_ps1), "alpha", "beta"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert proc.returncode == 7, proc.stderr
        expected_root = str(tmp_path / ".copilot-extensions" / "apps" / "worktree-manager")
        assert f"ROOT={expected_root}" in proc.stdout
        assert "ENGINE=\n" in proc.stdout.replace("\r\n", "\n")
        assert "ARGS=alpha,beta" in proc.stdout

        # Also verify resolve-runtime.ps1 dot-source contract (explicit + default root + AwPy alias)
        rr_ps1 = tmp_path / ".agent-worktrees" / "bin" / "resolve-runtime.ps1"
        rr_proc = subprocess.run(
            [
                shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                (
                    f"$env:AGENT_RT_ROOT = '{tmp_path / '.worktree-manager'}'; "
                    f". '{rr_ps1}'; "
                    'Write-Output "PY=$AgentRtPy"; Write-Output "AW=$AwPy"; Write-Output "RT=$env:AGENT_RT_ROOT"'
                ),
            ],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert rr_proc.returncode == 0, rr_proc.stderr
        assert str(slot / ".venv" / "Scripts" / "python.exe") in rr_proc.stdout
        assert f"AW={slot / '.venv' / 'Scripts' / 'python.exe'}" in rr_proc.stdout
        assert f"RT={expected_root}" in rr_proc.stdout

        # Default root (AGENT_RT_ROOT unset) resolves agent-worktrees and sets AwPy
        rr_default = subprocess.run(
            [
                shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                (
                    "Remove-Item Env:AGENT_RT_ROOT -ErrorAction SilentlyContinue; "
                    f". '{rr_ps1}'; "
                    'Write-Output "AW=$AwPy"'
                ),
            ],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert rr_default.returncode == 0, rr_default.stderr
        aw_py = (
            tmp_path / ".copilot-extensions" / "apps" / "agent-worktrees"
            / "versions" / "0.9.17-dev1" / ".venv" / "Scripts" / "python.exe"
        )
        assert f"AW={aw_py}" in rr_default.stdout

        # CMD shim remaps ROOT, HOME, and INSTALL_DIR (including legacy descendants)
        # AND preserves literal '!' in arguments without delayed-expansion mangling.
        (slot / "worktree-manager.cmd").write_text(
            "@echo off\r\n"
            "setlocal DisableDelayedExpansion\r\n"
            "echo ROOT=%WORKTREE_MANAGER_ROOT%\r\n"
            "echo HOME=%WORKTREE_MANAGER_HOME%\r\n"
            "echo INSTALL=%WORKTREE_MANAGER_INSTALL_DIR%\r\n"
            "echo ARGS=%*\r\n"
            "exit /b 9\r\n",
            encoding="utf-8",
        )
        legacy_slot_cmd = (
            tmp_path / ".worktree-manager" / "versions" / "0.9.16-dev1" / "worktree-manager.cmd"
        )
        cmd_env = {
            **env,
            "WORKTREE_MANAGER_ROOT": str(tmp_path / ".worktree-manager"),
            "WORKTREE_MANAGER_HOME": str(tmp_path / ".worktree-manager" / "sub"),
            "WORKTREE_MANAGER_INSTALL_DIR": str(tmp_path / ".worktree-manager"),
            "BANGVAR": "EXPANDED",
        }
        cmd_proc = subprocess.run(
            ["cmd.exe", "/c", str(legacy_slot_cmd), "hello!", "!BANGVAR!"],
            env=cmd_env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert cmd_proc.returncode == 9, cmd_proc.stderr
        assert f"ROOT={expected_root}" in cmd_proc.stdout
        assert f"HOME={expected_root}\\sub" in cmd_proc.stdout
        assert f"INSTALL={expected_root}" in cmd_proc.stdout
        assert "ARGS=hello! !BANGVAR!" in cmd_proc.stdout

        # PS1 shim: descendant suffix preservation, unpinned declared root_environment,
        # pipeline-input capability marker and $input forwarding.
        logger_slot = _seed_new_app(tmp_path, "agent-logger", "0.8.1")
        (logger_slot / "application.json").write_text(
            '{"name": "agent-logger", "root_environment": "AGENT_LOGGER_HOME"}\n',
            encoding="utf-8",
        )
        (logger_slot / "agent-logger.ps1").write_text(
            "$piped = @($input) -join ','\n"
            'Write-Output "LHOME=$env:AGENT_LOGGER_HOME"\n'
            'Write-Output "PIPED=$piped"\n',
            encoding="utf-8",
        )
        shims.install(tmp_path)
        logger_shim = tmp_path / ".agent-logger" / "versions" / "0.8.1" / "agent-logger.ps1"
        assert shims.PIPELINE_INPUT_CAPABILITY in logger_shim.read_text(encoding="utf-8")
        expected_logger = str(tmp_path / ".copilot-extensions" / "apps" / "agent-logger")
        unpinned_env = {k: v for k, v in env.items() if k != "AGENT_LOGGER_HOME"}
        ps_unpinned = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", f"'msg1','msg2' | & '{logger_shim}'"],
            env=unpinned_env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert ps_unpinned.returncode == 0, ps_unpinned.stderr
        assert f"LHOME={expected_logger}" in ps_unpinned.stdout
        assert "PIPED=msg1,msg2" in ps_unpinned.stdout

        desc_env = {**unpinned_env, "AGENT_LOGGER_HOME": str(tmp_path / ".agent-logger" / "sub")}
        ps_desc = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(logger_shim)],
            env=desc_env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert ps_desc.returncode == 0, ps_desc.stderr
        assert f"LHOME={expected_logger}\\sub" in ps_desc.stdout
    else:
        (slot / "worktree-manager.sh").write_text(
            "#!/bin/sh\n"
            "printf 'ROOT=%s\\n' \"$WORKTREE_MANAGER_ROOT\"\n"
            "printf 'HOME=%s\\n' \"${WORKTREE_MANAGER_HOME:-}\"\n"
            "printf 'ENGINE=%s\\n' \"${WORKTREE_MANAGER_ENGINE_ARGV:-}\"\n"
            "printf 'ARGS=%s\\n' \"$*\"\n"
            "exit 7\n",
            encoding="utf-8",
        )
        (slot / "worktree-manager.sh").chmod(0o755)
        logger_slot = _seed_new_app(tmp_path, "agent-logger", "0.8.1")
        (logger_slot / "application.json").write_text(
            '{"name": "agent-logger", "root_environment": "AGENT_LOGGER_HOME"}\n',
            encoding="utf-8",
        )
        (logger_slot / "agent-logger.sh").write_text(
            "#!/bin/sh\nprintf 'LHOME=%s\\n' \"${AGENT_LOGGER_HOME:-}\"\n",
            encoding="utf-8",
        )
        (logger_slot / "agent-logger.sh").chmod(0o755)
        shims.install(tmp_path)
        legacy_slot_sh = (
            tmp_path / ".worktree-manager" / "versions" / "0.9.16-dev1" / "worktree-manager.sh"
        )
        env = {
            **os.environ,
            "HOME": str(tmp_path),
            "WORKTREE_MANAGER_ROOT": str(tmp_path / ".worktree-manager"),
            "WORKTREE_MANAGER_HOME": str(tmp_path / ".worktree-manager" / "sub"),
            "WORKTREE_MANAGER_ENGINE_ARGV": str(tmp_path / ".agent-worktrees" / "versions" / "0.1" / "python"),
        }
        proc = subprocess.run(
            ["/bin/sh", str(legacy_slot_sh), "alpha", "beta"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert proc.returncode == 7, proc.stderr
        expected_root = str(tmp_path / ".copilot-extensions" / "apps" / "worktree-manager")
        assert f"ROOT={expected_root}" in proc.stdout
        assert f"HOME={expected_root}/sub" in proc.stdout
        assert "ENGINE=\n" in proc.stdout
        assert "ARGS=alpha beta" in proc.stdout

        unpinned_env = {k: v for k, v in env.items() if k != "AGENT_LOGGER_HOME"}
        logger_sh = tmp_path / ".agent-logger" / "versions" / "0.8.1" / "agent-logger.sh"
        unpinned_proc = subprocess.run(
            ["/bin/sh", str(logger_sh)],
            env=unpinned_env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert unpinned_proc.returncode == 0, unpinned_proc.stderr
        assert f"LHOME={tmp_path / '.copilot-extensions' / 'apps' / 'agent-logger'}" in unpinned_proc.stdout

        rr_sh = tmp_path / ".agent-worktrees" / "bin" / "resolve-runtime.sh"
        rr_proc = subprocess.run(
            [
                "/bin/sh", "-c",
                (
                    f'AGENT_RT_ROOT="{tmp_path / ".worktree-manager"}"; '
                    f'. "{rr_sh}"; printf "PY=%s\\nRT=%s\\n" "$AGENT_RT_PY" "$AGENT_RT_ROOT"'
                ),
            ],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert rr_proc.returncode == 0, rr_proc.stderr
        assert f"PY={slot / '.venv' / 'bin' / 'python'}" in rr_proc.stdout
        assert f"RT={expected_root}" in rr_proc.stdout


def test_e9_effective_selection_preserves_independent_runtime_source_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marketplace = RuntimeSource("marketplace")
    monkeypatch.setattr(footprints, "install_footprint", lambda _home=None: "legacy")
    assert runtime_source_update._effective_selection(marketplace) is None

    monkeypatch.setattr(footprints, "install_footprint", lambda _home=None: "new")
    from worktree_manager import source_config

    # Configuring Manager [source] with ref=dev and a fork must NOT bleed into
    # the independent RuntimeSource marketplace policy or synthesize allow_dev=True.
    monkeypatch.setattr(source_config, "resolved_repo", lambda: "https://github.com/fork/copilot-extensions.git")
    monkeypatch.setattr(source_config, "resolved_ref", lambda: "dev")
    effective = runtime_source_update._effective_selection(marketplace)
    assert effective is not None
    assert effective.channel == "main"
    assert effective.allow_dev is False
    assert effective.repo == marketplace.repo


def test_e9_targets_refuse_pre_fix_engine_and_exclude_ssh_carriers_on_new_footprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(footprints, "install_footprint", lambda _home=None: "new")
    def _row(name: str) -> dict[str, object]:
        return {
            "id": name, "title": name, "kind": "universal", "enabled": "yes",
            "installed": True, "payload": "1.0.0", "selected": "1.0.0",
            "running": "1.0.0", "source": "marketplace", "updatable": True, "limitation": "",
        }

    base_inventory = {
        "contract": 1,
        "entries": [_row("agent-worktrees"), _row("agent-ssh"), _row("agent-logger")],
        "runtime_sources": {
            "schema": runtime_source_update.SCHEMA,
            "version": runtime_source_update.CONTRACT,
        },
    }
    # Mixed-version: Manager upgraded first (or Worktrees rolled back to pre-fix)
    # lacks application_footprint_targeting -> refuse before installation.
    with pytest.raises(ValueError, match="application-footprint targeting"):
        runtime_source_update._targets(base_inventory, [])

    # Footprint-aware engine is accepted and SSH carriers stay excluded.
    aware_inventory: dict[str, Any] = {
        "contract": 1,
        "entries": base_inventory["entries"],
        "runtime_sources": {
            "schema": "copilot-extensions.prepared-runtime-sources",
            "version": 2,
            "prepared_install_source": 1,
            "application_footprint_targeting": 1,
            "target_contract": {
                "schema": "copilot-extensions.runtime-source-target", "version": 1,
            },
        },
    }
    assert runtime_source_update._targets(aware_inventory, []) == [
        "agent-logger", "agent-worktrees",
    ]


def test_agent_worktrees_slot_shims_enforce_fence_in_all_shell_variants(
    tmp_path: Path,
) -> None:
    """Worktrees slot/bin shims route through the fence-aware front door and refuse active fence."""
    def _write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    home = tmp_path
    _write(home / ".copilot-extensions" / "install-footprint", "new\n")
    _write(home / ".copilot-extensions" / "apps" / "agent-worktrees" / "current-version", "2.0.0\n")
    _write(home / ".agent-worktrees" / "current-version", "1.0.0\n")
    _write(home / ".agent-worktrees" / "versions" / "1.0.0" / "agent-worktrees.ps1", "old")
    shims.install(home)

    slot = home / ".agent-worktrees" / "versions" / "1.0.0"
    ps1_text = (slot / "agent-worktrees.ps1").read_text(encoding="utf-8")
    sh_text = (slot / "agent-worktrees.sh").read_text(encoding="utf-8")
    cmd_text = (slot / "agent-worktrees.cmd").read_text(encoding="utf-8")
    for text in (ps1_text, sh_text, cmd_text):
        assert "fence.json" in text
        assert ".local" in text

    # Raise a rollback write fence and verify real shim execution refuses with exit 126.
    _write(home / ".copilot-extensions" / "footprint-migration" / "fence.json", '{"migrationId":"m1"}\n')
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        assert shell is not None
        res_ps1 = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(slot / "agent-worktrees.ps1")],
            env=env, capture_output=True, text=True, check=False,
        )
        assert res_ps1.returncode == 126, res_ps1.stderr
        res_cmd = subprocess.run(
            ["cmd.exe", "/d", "/c", str(slot / "agent-worktrees.cmd")],
            env=env, capture_output=True, text=True, check=False,
        )
        assert res_cmd.returncode == 126, res_cmd.stderr
        # When a fence-aware front door exists in .local/bin, the slot shim delegates to it.
        _write(home / ".local" / "bin" / "agent-worktrees.ps1", "Write-Output 'front-door-hit'\nexit 0\n")
        res_door = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(slot / "agent-worktrees.ps1")],
            env=env, capture_output=True, text=True, check=False,
        )
        assert res_door.returncode == 0 and "front-door-hit" in res_door.stdout


def test_failed_shim_restoration_during_switch_rollback_holds_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If shims.remove() fails during forward-switch compensation, hold maintenance and do not resume."""
    from _footprint_migration_fixtures import FakeSteps, isolate_home, legacy_profile, run
    from worktree_manager import footprint_migration as migration

    home = isolate_home(tmp_path, monkeypatch)
    legacy_profile(home)

    class FailingVerifySteps(FakeSteps):
        def verify(self, context: Any) -> list[dict[str, Any]]:
            return [{"reason": "forced-verify-failure"}]

    steps = FailingVerifySteps(home)
    monkeypatch.setattr(shims, "install", lambda _h: {"status": "installed", "installed": 1, "files": []})

    def boom(_h: Path) -> dict[str, Any]:
        raise OSError("injected shim restoration failure")

    monkeypatch.setattr(shims, "remove", boom)

    result = run(migration.apply, home, steps)
    assert result["outcome"] == "failed", result
    assert "resume" not in steps.calls, steps.calls
    assert (home / ".copilot-extensions" / "maintenance").is_file()

